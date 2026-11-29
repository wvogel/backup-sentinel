"""The conductor's executor: carries out the real plan's actions on datastores switched to `active`.

`act(actions, obs, now)` is `engine.tick`'s `act`, called once per tick with the actions
`engine.active_actions` let through (verify, GC and prune on an `active` datastore, an abort of an own
verify there). In this order:

1. `settle`: every own task still open whose UPID is no longer running on its PBS gets its result from
   the task status, read through the connection that started it. An unreadable status leaves it open
   (tried again next tick); unreadable for LOST_AFTER, or its connection gone, it is closed as lost
   (no result) and from then on looks foreign to the observer: it is never aborted.
2. aborts: on a global stop every own running verify on an active datastore, once; then the planner's
   aborts. Only a task the observation shows running, ours and not a GC; always through the connection
   that started it. A GC is never aborted.
3. starts and prunes. Before each, the PBS is asked once per tick what runs now (the observation can be
   a minute old): a GC or verify of that datastore already running is not started a second time (the
   guard after a crash between the start and its record). At most one start of each kind per PBS host
   and MAX_PRUNES_PER_DATASTORE prunes per datastore per tick (the planner limits this already; the
   guard logs when it bites).

Record before relying on it: the own task is written right after PBS answers with the UPID, in its own
transaction. If that fails, the UPID is logged as an ERROR and the start is not repeated: the task then
looks foreign, occupies its slot and is never aborted (the safe outcome). A refused start is recorded as
a failed own task (the observer backs off from it next tick), a 403 also makes the readiness checklist
read the rights again. Nothing sleeps or retries inside a tick, and one action's failure never stops the
others. Every attempted action leaves one `conductor_decisions` row with mode "active".

The connection of a physical PBS host is chosen deterministically: its registration with the lowest id
that has a token. Status and abort of a task go through the connection recorded with it
(`conductor_tasks.pbs_connection_id`): PBS lets only the auth-id that started a task abort it.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from app import db
from app.services import job_view, notifications
from app.services.api_client import APIError
from app.services.conductor import dryrun, pbs_write, readiness
from app.services.conductor.model import Action, DsKey
from app.services.conductor.observer import LOST_PREFIX, Observation
from app.services.conductor.planner import MAX_PRUNES_PER_DATASTORE
from app.services.pbs import fetch_running_tasks, fetch_task_status

logger = logging.getLogger(__name__)

MODE = "active"  # conductor_decisions.mode of the executor's rows
# An own task whose status stays unreadable this long after it stopped running is closed as lost.
LOST_AFTER = timedelta(hours=24)
# conductor_tasks.detail once an abort was sent (the stop's own text, or "aborted: <reason>").
ABORT_PREFIX = "aborted"
STOP_DETAIL = "aborted on stop"
# A start or prune whose answer never came (timeout, connection lost): PBS may have done it.
UNKNOWN = "outcome unknown"
# Ticks an open start of unknown outcome waits for its task to show up before it is closed as failed.
UNKNOWN_TICKS = 2
# How far before the recorded start a task observed running may have begun to be adopted (clock skew).
_ADOPT_SLACK = timedelta(minutes=2)
PERMISSION = "permission"
# Reasons of decision rows for actions that were not carried out.
NO_CONNECTION = "no_connection"
ALREADY_RUNNING = "already_running"
RECHECK_FAILED = "recheck_failed"
GC_RUNNING = "gc_running"
_START_KINDS = {"start_gc": "gc", "start_verify": "verify"}
_DETAIL_MAX = 200
_HTTP_PREFIX = re.compile(r"^\S+ API returned HTTP \d+ for (?:[A-Z]+ )?\S+: ", re.S)

# Own task id -> when its status was first found unreadable (in memory: a restart starts the clock again).
_unreadable_since: dict[int, datetime] = {}
# Own task id of a start of unknown outcome -> ticks it has waited for its task (in memory, like the above).
_unknown_ticks: dict[int, int] = {}


def reset() -> None:
    """Forget what is kept between ticks (tests)."""
    _unreadable_since.clear()
    _unknown_ticks.clear()


def _unknown(exc: BaseException) -> bool:
    """An API error without an HTTP status: no answer (timeout, connection lost); PBS may have done it."""
    return isinstance(exc, APIError) and exc.status is None


# --- connections ---


def _has_token(conn: Mapping[str, Any]) -> bool:
    return bool(conn.get("api_token_id")) and bool(conn.get("api_token_secret"))


def connections_by_host(conns: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Physical PBS host -> the connection the executor starts with: the lowest id that has a token."""
    chosen: dict[str, Mapping[str, Any]] = {}
    for conn in sorted(conns, key=lambda c: c["id"]):
        if _has_token(conn):
            chosen.setdefault(job_view.pbs_host(conn["api_url"]), conn)
    return chosen


# --- small helpers ---


def short(exc: BaseException) -> str:
    """A refusal in a few words: PBS's message without the client's prefix and JSON wrapping."""
    text = _HTTP_PREFIX.sub("", str(exc)).strip()
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("message"):
        text = str(body["message"]).strip()
    return text[:_DETAIL_MAX] or type(exc).__name__


def _label(*parts: str) -> str:
    return "/".join(p for p in parts if p)


def _notify(kind: str, subject: str, detail: str = "") -> None:
    try:
        notifications.notify_conductor(kind, subject, detail)
    except Exception:  # a notification never stops the executor
        logger.exception("Conductor: notification %s for %s failed", kind, subject)


# --- 1. settle ---


def settle(obs: Observation, now: datetime, conns: list[Mapping[str, Any]] | None = None) -> None:
    """Close every open own task that no longer runs, with its result (see the module docstring)."""
    conns = db.list_pbs_connections() if conns is None else conns
    by_id = {c["id"]: c for c in conns if _has_token(c)}
    running = {(t.ds[0], t.upid) for t in obs.state.tasks if t.upid}
    open_ids: set[int] = set()
    rows = db.open_own_tasks()
    for row in rows:
        open_ids.add(row["id"])
        try:
            if not row["upid"] and row["detail"] == UNKNOWN:
                _adopt_or_wait(row, obs, now)
            else:
                _settle_one(row, running, by_id, now)
        except Exception:
            logger.exception("Conductor: settling own task %s (%s) failed", row["id"], row["upid"])
    for memo in (_unreadable_since, _unknown_ticks):
        for task_id in [i for i in memo if i not in open_ids]:
            del memo[task_id]


def _adopt_or_wait(row: Mapping[str, Any], obs: Observation, now: datetime) -> None:
    """A start whose answer never came: a task of that kind on that datastore (and group, for a verify)
    observed running, started no earlier than the record and not anyone's own yet, is taken as it (its
    UPID goes into the row; from then on it is an ordinary own task). Otherwise, after UNKNOWN_TICKS
    ticks, the row is closed as failed (the observer backs off from it)."""
    own = db.own_upids(now - timedelta(days=35))
    candidates = sorted(
        (
            t
            for t in obs.state.tasks
            if t.upid
            and t.upid not in own
            and t.kind == row["kind"]
            and t.ds == (row["pbs_host"], row["store"])
            and (row["kind"] != "verify" or (t.ns, t.group) == (row["ns"] or "", row["grp"] or ""))
            and t.started >= row["started_at"] - _ADOPT_SLACK
        ),
        key=lambda t: t.started,
    )
    if candidates:
        upid = candidates[0].upid
        db.adopt_own_task(row["id"], upid)
        _unknown_ticks.pop(row["id"], None)
        logger.info("Conductor: own %s of unknown outcome on %s adopted as %s", row["kind"],
                    _label(row["pbs_host"], row["store"]), upid)  # fmt: skip
        return
    ticks = _unknown_ticks.get(row["id"], 0) + 1
    _unknown_ticks[row["id"]] = ticks
    if ticks >= UNKNOWN_TICKS:
        _unknown_ticks.pop(row["id"], None)
        db.finish_own_task(row["id"], ended_at=now, ok=False, detail=f"{UNKNOWN}; no task of it seen")
        logger.warning("Conductor: own %s of unknown outcome on %s: no task seen; closed as failed", row["kind"],
                       _label(row["pbs_host"], row["store"]))  # fmt: skip


def _settle_one(
    row: Mapping[str, Any], running: set[tuple[str, str]], by_id: Mapping[int, Mapping[str, Any]], now: datetime
) -> None:
    upid = row["upid"]
    if not upid:
        db.finish_own_task(row["id"], ended_at=now, ok=None, detail=f"{LOST_PREFIX} no task id")
        return
    conn = by_id.get(row["pbs_connection_id"])
    if conn is None:
        logger.warning(
            "Conductor: own task %s on %s: the connection that started it is gone; not aborted, settled as lost",
            upid,
            row["pbs_host"],
        )
        db.finish_own_task(
            row["id"], ended_at=now, ok=None, detail=f"{LOST_PREFIX} the PBS connection that started it is gone"
        )
        return
    if (row["pbs_host"], upid) in running:
        _unreadable_since.pop(row["id"], None)
        return
    try:
        status = fetch_task_status(dict(conn), upid)
    except Exception as exc:
        first = _unreadable_since.setdefault(row["id"], now)
        if now - first >= LOST_AFTER:
            logger.warning("Conductor: status of own task %s unreadable for 24 h; settled as lost", upid)
            db.finish_own_task(
                row["id"], ended_at=now, ok=None, detail=f"{LOST_PREFIX} status unreadable for 24 h: {short(exc)}"
            )
        elif first == now:
            logger.warning("Conductor: status of own task %s unreadable (%s); asked again next tick", upid, exc)
        return
    _unreadable_since.pop(row["id"], None)
    if status["running"]:
        return
    exit_text = status["exitstatus"] or "unknown"
    detail = str(row["detail"] or "")
    ok: bool | None
    if exit_text == "OK" or exit_text.startswith("WARNINGS"):  # PBS's own reading of a task's end
        ok, detail = True, (detail or (exit_text if exit_text != "OK" else ""))
    elif detail.startswith(ABORT_PREFIX):  # Sentinel aborted it: no result, and no failure to back off from
        ok, detail = None, f"{detail}: {exit_text}"[:_DETAIL_MAX]
    else:
        ok, detail = False, exit_text[:_DETAIL_MAX]
    db.finish_own_task(row["id"], ended_at=status["ended"] or now, ok=ok, detail=detail)
    if ok is False and row["kind"] == "gc":
        _notify("gc_failed", _label(row["pbs_host"], row["store"]), exit_text)
    elif ok is False and row["kind"] == "verify":
        _notify("verify_corrupt", _label(row["pbs_host"], row["store"], row["ns"], row["grp"]), exit_text)


# --- the state's own alerts ---


def _notify_state(obs: Observation, now: datetime) -> None:
    for key in sorted(obs.verify_mismatch):
        _notify("provenance_mismatch", _label(*key))
    for d in obs.state.datastores:
        if d.mode != MODE or not d.known or d.last_gc_end is None:
            continue
        if now - d.last_gc_end > 2 * timedelta(days=d.gc_interval_days):
            _notify("gc_overdue", _label(*d.key), f"{d.last_gc_end:%Y-%m-%d %H:%M} UTC")


# --- 2./3. aborts, starts and prunes ---


class _Run:
    """One tick of the executor: its connections, what PBS runs now (asked once per host), its guards
    and the decision rows it writes."""

    def __init__(self, obs: Observation, now: datetime, conns: list[Mapping[str, Any]]) -> None:
        self.obs = obs
        self.now = now
        self.by_host = connections_by_host(conns)
        self.by_id = {c["id"]: c for c in conns if _has_token(c)}
        self.own = {r["upid"]: r for r in db.open_own_tasks() if r["upid"]}
        self.rows: list[dict[str, Any]] = []
        self._running: dict[str, list[dict[str, Any]] | None] = {}
        self._started: set[tuple[str, str]] = set()
        self._prunes: dict[DsKey, int] = {}
        self._guard_logged: set[tuple[str, Any]] = set()

    # rows

    def row(self, action: Action, *, seconds: int = 0, upid: str = "", task_id: int | None = None,
            reason: str | None = None) -> None:  # fmt: skip
        row = dryrun.decision_row(action, self.now, seconds, mode=MODE)
        row["upid"] = upid or action.upid
        row["task_id"] = task_id
        if reason is not None:
            row["reason"] = reason
        self.rows.append(row)

    def _conn(self, action: Action) -> Mapping[str, Any] | None:
        conn = self.by_host.get(action.ds[0]) if action.ds else None
        if conn is None:
            logger.warning("Conductor: no PBS connection with a token for %s; %s not carried out",
                           action.ds[0] if action.ds else "?", action.kind)  # fmt: skip
            self.row(action, reason=NO_CONNECTION)
        return conn

    def _guard(self, what: tuple[str, Any], text: str) -> None:
        if what not in self._guard_logged:
            self._guard_logged.add(what)
            logger.warning("Conductor executor guard: %s", text)

    def running(self, host: str, conn: Mapping[str, Any]) -> list[dict[str, Any]] | None:
        """What runs on the PBS now, asked once per host per tick; None when it cannot be read."""
        if host not in self._running:
            try:
                self._running[host] = fetch_running_tasks(dict(conn))
            except Exception as exc:
                logger.warning("Conductor: running tasks of PBS %s unreadable (%s); nothing started there", host, exc)
                self._running[host] = None
        return self._running[host]

    def record(self, kind: str, action: Action, conn: Mapping[str, Any], upid: str = "", *, ended: bool = False,
               ok: bool | None = None, detail: str = "", snapshot: datetime | None = None,
               keep: Mapping[str, int] | None = None) -> int | None:  # fmt: skip
        """The own task, in its own transaction; None when it could not be written."""
        try:
            return db.record_own_task(
                pbs_host=action.ds[0],
                store=action.ds[1],
                ns=action.ns,
                grp=action.group,
                kind=kind,
                upid=upid,
                started_at=self.now,
                ended_at=self.now if ended else None,
                ok=ok,
                detail=detail,
                snapshot_time=snapshot,
                keep=dict(keep) if keep else None,
                pbs_connection_id=conn["id"],
            )
        except Exception:
            if upid:
                logger.error(
                    "Conductor: %s %s was STARTED on PBS but could not be recorded; it counts as foreign"
                    " (occupies its slot, never aborted) and is not started again",
                    kind,
                    upid,
                    exc_info=True,
                )
            else:
                logger.exception("Conductor: recording the %s of %s failed", kind, _label(*action.ds))
            return None

    def failed(self, action: Action, kind: str, conn: Mapping[str, Any], exc: BaseException, *,
               snapshot: datetime | None = None, keep: Mapping[str, int] | None = None) -> None:  # fmt: skip
        """A refused start or prune: a failed own task (the observer backs off from it)."""
        if isinstance(exc, APIError) and exc.status == 403:
            detail = PERMISSION
            readiness.reset()  # the checklist reads the rights again
        elif isinstance(exc, ValueError):
            detail = f"refused: {exc}"[:_DETAIL_MAX]
        else:
            detail = short(exc)
        target = _label(*action.ds, action.ns, action.group)
        logger.warning("Conductor: %s of %s refused: %s", kind, target, detail)
        task_id = self.record(kind, action, conn, ended=True, ok=False, detail=detail, snapshot=snapshot, keep=keep)
        self.row(action, task_id=task_id)
        if kind == "gc":
            _notify("gc_failed", _label(*action.ds), detail)

    # aborts

    def _send_abort(self, own: Mapping[str, Any], detail: str) -> bool:
        conn = self.by_id.get(own["pbs_connection_id"])
        if conn is None:  # settle closed it as lost already: never aborted
            return False
        try:
            pbs_write.abort_task(conn, own["upid"])
        except ValueError as exc:  # the writer refuses to abort this task (only a verify may be aborted)
            logger.error("Conductor: abort of %s refused by the writer, not aborted: %s", own["upid"], exc)
            return False
        except APIError as exc:
            logger.warning("Conductor: abort of %s failed: %s", own["upid"], short(exc))
            return False
        try:
            db.note_own_task(own["id"], detail)
        except Exception:
            logger.exception("Conductor: abort of %s sent but not noted", own["upid"])
        return True

    def _abortable(self, upid: str) -> Mapping[str, Any] | None:
        """The own open task of a UPID the observation shows running, ours, not a GC, no abort sent yet."""
        task = next((t for t in self.obs.state.tasks if t.upid == upid), None)
        own = self.own.get(upid)
        if task is None or not task.ours or task.kind == "gc" or own is None or own["kind"] == "gc":
            return None
        if str(own["detail"] or "").startswith(ABORT_PREFIX):
            return None
        return own

    def abort_on_stop(self) -> None:
        """Global stop: every own running verify on an active datastore, once (never a GC)."""
        active = {d.key for d in self.obs.state.datastores if d.mode == MODE}
        for upid, own in sorted(self.own.items(), key=lambda item: item[1]["id"]):
            if own["kind"] != "verify" or (own["pbs_host"], own["store"]) not in active:
                continue
            if self._abortable(upid) is None:
                continue
            action = Action(kind="abort", ds=(own["pbs_host"], own["store"]), ns=own["ns"], group=own["grp"],
                            upid=upid, reason="global_stop")  # fmt: skip
            if self._send_abort(own, STOP_DETAIL):
                self.row(action, task_id=own["id"])

    def abort(self, action: Action) -> None:
        own = self._abortable(action.upid)
        if own is None:
            self._guard(("abort", action.upid), f"abort of {action.upid} refused: not an own running verify")
            return
        if self._send_abort(own, f"{ABORT_PREFIX}: {action.reason}"[:_DETAIL_MAX]):
            self.row(action, task_id=own["id"])

    # starts

    def start(self, action: Action) -> None:
        kind = _START_KINDS[action.kind]
        host, store = action.ds
        if (host, kind) in self._started:
            self._guard((kind, host), f"a second {kind} start on PBS {host} in one tick held back")
            return
        conn = self._conn(action)
        if conn is None:
            return
        running = self.running(host, conn)
        if running is None:
            self.row(action, reason=RECHECK_FAILED)
            return
        if any(t["kind"] == kind and t["store"] == store for t in running):
            logger.info("Conductor: a %s already runs on %s; not started again", kind, _label(host, store))
            self.row(action, reason=ALREADY_RUNNING)
            return
        self._started.add((host, kind))
        snapshot = action.snapshots[0] if len(action.snapshots) == 1 else None
        if len(action.snapshots) > 1:
            self._guard(("snapshots", action), f"verify of {action.group} named several snapshots: the whole group")
        try:
            if kind == "gc":
                upid = pbs_write.start_gc(conn, store)
            else:
                upid = pbs_write.start_verify(
                    conn,
                    store,
                    action.ns,
                    action.group,
                    ignore_verified=action.ignore_verified,
                    outdated_after_days=action.outdated_after_days,
                    read_threads=action.read_threads,
                    snapshot=snapshot,
                )
        except (APIError, ValueError) as exc:
            if kind == "gc" and isinstance(exc, APIError) and exc.status == 400 and "already running" in str(exc):
                logger.info("Conductor: GC on %s already running (started by someone else)", _label(host, store))
                self.row(action, reason=ALREADY_RUNNING)
                return
            if _unknown(exc):  # PBS may have started it: open, without UPID, settled by what is observed next
                logger.warning("Conductor: start of %s on %s: no answer (%s); outcome unknown", kind,
                               _label(host, store, action.ns, action.group), exc)  # fmt: skip
                task_id = self.record(kind, action, conn, detail=UNKNOWN, snapshot=snapshot)
                self.row(action, task_id=task_id, reason=UNKNOWN.replace(" ", "_"))
                return
            self.failed(action, kind, conn, exc, snapshot=snapshot)
            return
        task_id = self.record(kind, action, conn, upid, snapshot=snapshot)
        seconds = dryrun.expected_seconds(action, self.obs.state, self.obs)
        self.row(action, seconds=seconds, upid=upid, task_id=task_id)

    def prune(self, action: Action) -> None:
        host, store = action.ds
        if self._prunes.get(action.ds, 0) >= MAX_PRUNES_PER_DATASTORE:
            self._guard(("prune", action.ds), f"more than {MAX_PRUNES_PER_DATASTORE} prunes on {host}/{store}")
            return
        conn = self._conn(action)
        if conn is None:
            return
        running = self.running(host, conn)
        if running is None:
            self.row(action, reason=RECHECK_FAILED)
            return
        if any(t["kind"] == "gc" and t["store"] == store for t in running):  # never prune while GC runs
            self.row(action, reason=GC_RUNNING)
            return
        self._prunes[action.ds] = self._prunes.get(action.ds, 0) + 1
        keep = dict(action.keep or {})
        try:
            pbs_write.prune_group(conn, store, action.ns, action.group, keep)
        except (APIError, ValueError) as exc:
            if _unknown(exc):  # PBS may have pruned: ended without a result; the next listing tells
                logger.warning("Conductor: prune of %s: no answer (%s); outcome unknown",
                               _label(host, store, action.ns, action.group), exc)  # fmt: skip
                task_id = self.record("prune", action, conn, ended=True, ok=None, detail=UNKNOWN, keep=keep)
                self.row(action, task_id=task_id, reason=UNKNOWN.replace(" ", "_"))
                return
            self.failed(action, "prune", conn, exc, keep=keep)
            return
        task_id = self.record("prune", action, conn, ended=True, ok=True, keep=keep)
        self.row(action, task_id=task_id)

    def attempt(self, action: Action) -> None:
        try:
            if action.kind == "abort":
                self.abort(action)
            elif action.kind in _START_KINDS:
                self.start(action)
            elif action.kind == "prune":
                self.prune(action)
            else:
                self._guard(("kind", action.kind), f"{action.kind} is not carried out in stage 2")
        except Exception:  # one action's failure never stops the others
            logger.exception("Conductor: %s on %s failed", action.kind, _label(*(action.ds or ())))


def act(actions: list[Action], obs: Observation, now: datetime) -> None:
    """Carry out one tick's actions (see the module docstring). Never raises."""
    try:
        conns = db.list_pbs_connections()
    except Exception:
        logger.exception("Conductor: PBS connections unreadable; nothing carried out")
        return
    try:
        settle(obs, now, conns)
    except Exception:
        logger.exception("Conductor: settling own tasks failed")
    try:
        _notify_state(obs, now)
    except Exception:
        logger.exception("Conductor: notifications failed")
    try:
        run = _Run(obs, now, conns)
    except Exception:
        logger.exception("Conductor: own tasks unreadable; nothing carried out")
        return
    if obs.state.global_stopped:
        try:
            run.abort_on_stop()
        except Exception:
            logger.exception("Conductor: aborting on stop failed")
    for action in [a for a in actions if a.kind == "abort"] + [a for a in actions if a.kind != "abort"]:
        run.attempt(action)
    try:
        db.insert_conductor_decisions(run.rows)
    except Exception:
        logger.exception("Conductor: %d decision row(s) of the executor not written", len(run.rows))
