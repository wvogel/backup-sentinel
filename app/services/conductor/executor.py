"""The conductor's executor: carries out the real plan's actions on datastores switched to `active`.

`act(actions, obs, now)` is `engine.tick`'s `act`, called once per tick with the actions
`engine.active_actions` let through (verify, GC and prune on an `active` datastore, an abort of an own
verify there). In this order:

1. `settle`: every own task still open whose UPID is no longer running on its PBS gets its result from
   the task status, read through the connection that started it. An unreadable status leaves it open
   (tried again next tick); unreadable for LOST_AFTER, or its connection gone, it is closed as lost
   (no result) and from then on looks foreign to the observer: it is never aborted. A start of unknown
   outcome (no answer) takes the UPID of the matching task observed right after - only one started by the
   same auth-id - or is closed after UNKNOWN_TICKS ticks. A task that ended failed (or with warnings) keeps the
   excerpt of its log (`task_log.pbs_excerpt`: one short read, never failing the settle); a failed verify also
   keeps its group's backup times as PBS lists them right after it (no verify of the group again until it changed,
   `observer.failed_verify_unchanged`) and raises exactly one alarm per task: `verify_corrupt` when PBS flags a
   snapshot of the group failed by this very task, else `verify_failed` - both with the first error lines.
2. aborts: on a global stop every own OPEN verify, whatever its datastore's mode now, once; then the
   planner's aborts (only a task the observation shows running, ours, not a GC). Always through the
   connection that started it, and the writer refuses a UPID of another auth-id. A GC is never aborted.
3. starts and prunes. Before each, the PBS is asked once per tick what runs now, through a connection that
   may list ALL tasks (the observation can be a minute old): a GC or verify of that datastore already
   running is not started a second time (the guard after a crash between the start and its record), no
   prune while a GC runs; unreadable → nothing. At most one start of each kind per datastore and
   MAX_PRUNES_PER_DATASTORE prunes per datastore per tick (the planner limits this already; the guard
   logs when it bites). The fresh read also completes the pair: no GC while a verify or prune of the
   datastore runs, no verify while a GC runs. After PBS refused a kind on a datastore for lack of rights
   (403), that kind is held there for PERMISSION_HOLD (in memory). Right before EVERY write (start, prune,
   protect/unprotect) the datastore's switch and the global and PBS switches are read again from the
   database: a datastore no longer `active` (SWITCHED_OFF), or stop, pause or maintenance set meanwhile
   (HELD_BY_SWITCH), gets nothing more this tick. Aborts are not held by this: they only end work.
4. protect / unprotect of one snapshot (protection follows the source): a synchronous metadata write, so
   no re-check of what runs (never blocked by GC, verify or sync), at most MAX_PROTECTS_PER_DATASTORE per
   datastore per tick. Recorded as an ended own task with its `snapshot_time` (ok True; refused: False; no
   answer: no result, "outcome unknown") - the observer lays it over the listing until the next listing
   shows it, so it is not sent again blindly. A 403 holds both kinds on that datastore. Before the write the
   live flag is read: a protect only of a copy PBS shows unprotected now (already protected: nothing sent,
   nothing recorded), an unprotect only while the source - read through its own PBS - shows `false`. The own
   task stores the source namespace the protection follows (provenance for a later unprotect).

Record before relying on it: the own task is written right after PBS answers with the UPID, in its own
transaction. If that fails, the UPID is logged as an ERROR and the start is not repeated: the task then
looks foreign, occupies its slot and is never aborted (the safe outcome). A refused start is recorded as
a failed own task (the observer backs off from it next tick), a 403 also makes the readiness checklist
read the rights again. Nothing sleeps or retries inside a tick, and one action's failure never stops the
others. Every action received leaves a `conductor_decisions` row with mode "active" (a held or refused
one with the reason why, see REASONS) - a held action ONE row per hold, not one per tick: the planner plans
it again every minute (memory per action and reason, forgotten after an hour unseen, renewed after 24 h);
the abort on stop leaves one per verify it aborted.

The connection of a physical PBS host is chosen deterministically (`connection_for`): its registration
with the lowest id that has a token. Status and abort of a task go through the connection recorded with
it (`conductor_tasks.pbs_connection_id`): PBS lets only the auth-id that started a task abort it.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db
from app.services import job_view, notifications, task_log_excerpt
from app.services.api_client import APIError

# stage 4: offsite - sync_exec (pulls) imports this module back
from app.services.conductor import (
    backup_exec,
    dryrun,
    guest_names,
    observer,
    pbs_write,
    readiness,
    snapshot_notes,
    sync_exec,
    task_log,
)
from app.services.conductor.model import Action, DsKey
from app.services.conductor.observer import LOST_PREFIX, Observation
from app.services.conductor.planner import (
    GC_WAITS_FOR_PULL,
    MAX_PROTECTS_PER_DATASTORE,
    MAX_PRUNES_PER_DATASTORE,
    REQUEST_OVER,
    REQUESTED,
    protected_without_copy,
    pull_waits,
    verify_count,
)
from app.services.pbs import (
    fetch_gc_result,
    fetch_group_snapshots,
    fetch_pull_fetched,
    fetch_running_tasks,
    fetch_snapshot_notes,
    fetch_snapshot_protected,
    fetch_task_status,
    may_list_all_tasks,
)
from app.services.vzdump_log import guest_name_from_notes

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
# After a 403 for a kind on a datastore: that kind is not tried there again for this long.
PERMISSION_HOLD = timedelta(hours=1)
# A GC that found the chunk store locked by another GC (PBS datastore.rs: "Start GC failed - (already
# running/locked)"): no result, no alarm.
_GC_LOCKED = ("already running/locked", "already running")
# Reasons of decision rows (i18n: conductor.reason.<reason>) for actions not carried out as planned.
NO_CONNECTION = "no_connection"
ALREADY_RUNNING = "already_running"
RECHECK_FAILED = "recheck_failed"
GC_RUNNING = "gc_running"
VERIFY_RUNNING = "verify_running"
PRUNE_RUNNING = "prune_running"
SWITCHED_OFF = "switched_off"  # the datastore is no longer active (handed back or switched) since the plan
HELD_BY_SWITCH = "held_by_switch"  # stop, pause or PBS maintenance was set since the plan
OUTCOME_UNKNOWN = "outcome_unknown"
GLOBAL_STOP = "global_stop"
PERMISSION_HELD = "permission_hold"
GUARD_ONE_START = "guard_one_start"
GUARD_PRUNE_LIMIT = "guard_prune_limit"
GUARD_PROTECT_LIMIT = "guard_protect_limit"
ALREADY_PROTECTED = "already_protected"  # the copy is protected already (a human's stays a human's)
SOURCE_STILL_PROTECTED = "source_still_protected"  # the source is protected again: no unprotect
NOT_ABORTABLE = "not_abortable"
ABORT_FAILED = "abort_failed"
ABORT_SENT = "abort_sent"
UNSUPPORTED = "unsupported_kind"
REQUEST_GONE = "request_gone"  # the request a protect / unprotect was planned for is over since the plan
NOTES_GIVE_UP = timedelta(hours=24)  # a comment whose snapshot is not listed (any more) is dropped after this
REASONS = (
    NO_CONNECTION, ALREADY_RUNNING, RECHECK_FAILED, GC_RUNNING, OUTCOME_UNKNOWN, GLOBAL_STOP, PERMISSION_HELD,
    GUARD_ONE_START, GUARD_PRUNE_LIMIT, GUARD_PROTECT_LIMIT, NOT_ABORTABLE, ABORT_FAILED, ABORT_SENT, UNSUPPORTED,
    ALREADY_PROTECTED, SOURCE_STILL_PROTECTED, VERIFY_RUNNING, PRUNE_RUNNING, SWITCHED_OFF, HELD_BY_SWITCH,
    REQUEST_GONE,
)  # fmt: skip
_START_KINDS = {"start_gc": "gc", "start_verify": "verify"}
_PROTECTION_KINDS = ("protect", "unprotect")
# The kind a 403 holds: both protection kinds need the same privilege.
_HOLD_KIND = {"unprotect": "protect"}
_DETAIL_MAX = 200
_HTTP_PREFIX = re.compile(r"^\S+ API returned HTTP \d+ for (?:[A-Z]+ )?\S+: ", re.S)

# In memory (a restart starts these again; each errs on the safe side):
_unreadable_since: dict[int, datetime] = {}  # own task id -> status first found unreadable
_unknown_ticks: dict[int, int] = {}  # own task id of a start of unknown outcome -> ticks waited
_permission_held: dict[tuple[str, DsKey], datetime] = {}  # (kind, datastore) -> held until
_abort_logged: dict[str, datetime] = {}  # UPID whose refused abort was logged -> when (forgotten after a day)
_ABORT_LOG_KEEP = timedelta(days=1)
# A held action leaves ONE row per hold: (kind, datastore, ns, group, upid or protected snapshot) -> (reason,
# first row, last seen).
_held_rows: dict[tuple, tuple[str, datetime, datetime]] = {}
# The reasons whose row is written once per hold (the planner plans the held action again every minute).
_HOLD_REASONS = {
    NO_CONNECTION, ALREADY_RUNNING, RECHECK_FAILED, GC_RUNNING, PERMISSION_HELD, GUARD_ONE_START,
    GUARD_PRUNE_LIMIT, GUARD_PROTECT_LIMIT, NOT_ABORTABLE, ABORT_FAILED, ABORT_SENT, UNSUPPORTED,
    ALREADY_PROTECTED, SOURCE_STILL_PROTECTED, VERIFY_RUNNING, PRUNE_RUNNING, SWITCHED_OFF, HELD_BY_SWITCH,
}  # fmt: skip
_HELD_UNSEEN = timedelta(hours=1)  # an action not seen this long is forgotten
# A protection held because the live flag said so (already protected / source still protected) is not asked
# again for this long: (the held-rows key) -> (reason, when the live flag was read).
_LIVE_HOLD = timedelta(minutes=15)
# Naming snapshots (snapshot_notes): one that could not be named (gone since the listing, PBS's refusal, no
# answer) is not tried again before the listing is fresh; a datastore whose token may not write notes rests.
_NOTE_RETRY = timedelta(hours=6)
_note_tried: dict[tuple, datetime] = {}  # (group key, snapshot time) -> last try
_note_held: dict[DsKey, datetime] = {}  # datastore -> no notes written until (403)
_live_held: dict[tuple, tuple[str, datetime]] = {}
_HELD_RENEW = timedelta(hours=24)  # a hold lasting this long gets its row again


def reset() -> None:
    """Forget what is kept between ticks (tests)."""
    _unreadable_since.clear()
    _unknown_ticks.clear()
    _permission_held.clear()
    _abort_logged.clear()
    _held_rows.clear()
    _live_held.clear()
    _note_tried.clear()
    _note_held.clear()
    _fetched_unreadable.clear()
    _gc_result_unreadable.clear()
    from app.services.conductor import job_tidy, sync_exec  # both import this module

    sync_exec.reset_idle()
    job_tidy.reset()


def _forget_held(now: datetime) -> None:
    for upid in [u for u, at in _abort_logged.items() if now - at > _ABORT_LOG_KEEP]:
        del _abort_logged[upid]
    for key in [k for k, (_r, _first, seen) in _held_rows.items() if now - seen >= _HELD_UNSEEN]:
        del _held_rows[key]
    for key in [k for k, (_r, at) in _live_held.items() if now - at >= _LIVE_HOLD]:
        del _live_held[key]
    for key in [k for k, at in _note_tried.items() if now - at >= _NOTE_RETRY]:
        del _note_tried[key]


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


def connection_for(host: str, conns: Iterable[Mapping[str, Any]] | None = None) -> Mapping[str, Any] | None:
    """The connection the executor uses for a physical PBS host (None: no registration with a token).
    Readiness checks the rights on exactly this one."""
    return connections_by_host(db.list_pbs_connections() if conns is None else conns).get(host)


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


def _guest_of(subject: str) -> str:
    """The guest of a group subject ("pbs/store[/ns]/vm/100", `_label`), by its place in the last tick."""
    parts = subject.split("/")
    if len(parts) < 4 or parts[-2] not in ("vm", "ct", "host"):
        return ""
    from app.services.conductor import guest_names

    return guest_names.by_place()((parts[0], parts[1], "/".join(parts[2:-2]), "/".join(parts[-2:]))) or ""


def _notify(kind: str, subject: str, detail: str = "", **params: Any) -> None:
    try:
        params.setdefault("guest", lambda: _guest_of(subject))
        notifications.notify_conductor(kind, subject, detail, **params)
    except Exception:  # a notification never stops the executor
        logger.exception("Conductor: notification %s for %s failed", kind, subject)


# --- 1. settle ---


def settle(obs: Observation, now: datetime, conns: list[Mapping[str, Any]] | None = None) -> None:
    """Close every open own task that no longer runs, with its result (see the module docstring)."""
    conns = db.list_pbs_connections() if conns is None else conns
    by_id = {c["id"]: c for c in conns if _has_token(c)}
    running = {(t.ds[0], t.upid) for t in obs.state.tasks if t.upid}
    open_ids: set[int] = set()
    for row in db.open_own_tasks():
        if row["kind"] == "backup":  # stage 3: an own backup on PVE is settled by backup_exec
            continue
        open_ids.add(row["id"])
        try:
            if not row["upid"] and row["detail"] == UNKNOWN:
                _adopt_or_wait(row, obs, by_id, now)
            else:
                _settle_one(row, running, by_id, now)
        except Exception:
            logger.exception("Conductor: settling own task %s (%s) failed", row["id"], row["upid"])
    for memo in (_unreadable_since, _unknown_ticks):
        for task_id in [i for i in memo if i not in open_ids]:
            del memo[task_id]
    try:
        keep_pull_fetched(by_id, now)
    except Exception:
        logger.exception("Conductor: reading what ended pulls fetched failed")
    try:
        keep_gc_results(by_id, now)
    except Exception:
        logger.exception("Conductor: reading what ended GCs freed failed")
    try:
        keep_verify_results(by_id, now)
    except Exception:
        logger.exception("Conductor: reading what ended verifies read failed")


PULL_FETCHED_DAYS = 14  # as long as the destination's GC waits for an interrupted pull (planner)
PULL_FETCHED_PER_TICK = 3
_fetched_unreadable: set[int] = set()  # ended pulls whose log could not be read in this process: not asked again


def keep_pull_fetched(by_id: Mapping[int, Mapping[str, Any]], now: datetime) -> None:
    """Keep what the ended own pulls fetched, volume by volume, from their logs (`pbs.pull_fetched`): a few per
    tick, the newest first - the one that just ended, and once those of the days before. A resumed pull's
    display tells from it which volumes the target has an older state of. Read-only; a log that cannot be
    read is left out for this process."""
    rows = db.pulls_without_fetched(
        now - timedelta(days=PULL_FETCHED_DAYS), PULL_FETCHED_PER_TICK + len(_fetched_unreadable)
    )
    for row in [r for r in rows if r["id"] not in _fetched_unreadable][:PULL_FETCHED_PER_TICK]:
        conn = by_id.get(row["pbs_connection_id"])
        if conn is None:
            _fetched_unreadable.add(row["id"])
            continue
        try:
            fetched = fetch_pull_fetched(dict(conn), row["upid"], timeout=task_log.SHORT_TIMEOUT)
        except Exception as exc:
            _fetched_unreadable.add(row["id"])
            logger.info(
                "Conductor: log of the ended pull %s unreadable (%s); its volumes stay unknown", row["upid"], exc
            )
            continue
        db.note_pull_fetched(row["id"], fetched)


def _auth_id(upid: str) -> str | None:
    try:
        return pbs_write.upid_auth_id(upid)
    except ValueError:
        return None


def _adopt_or_wait(
    row: Mapping[str, Any], obs: Observation, by_id: Mapping[int, Mapping[str, Any]], now: datetime
) -> None:
    """A start whose answer never came: a task of that kind on that datastore (and group, for a verify)
    observed running, started no earlier than the record and not anyone's own yet, is taken as it (its
    UPID goes into the row; from then on it is an ordinary own task) - but only one started by the
    recording connection's token. Such a task of another user means ours did not start: closed without a
    result. Otherwise, after UNKNOWN_TICKS ticks, closed as failed (the observer backs off from it)."""
    conn = by_id.get(row["pbs_connection_id"])
    if conn is None:
        db.finish_own_task(row["id"], ended_at=now, ok=None,
                           detail=f"{LOST_PREFIX} {UNKNOWN}; the PBS connection that started it is gone")  # fmt: skip
        return
    own = db.own_upids(now - timedelta(days=35))
    candidates = sorted(
        (
            t
            for t in obs.state.tasks
            if t.upid
            and t.upid not in own
            and t.kind == row["kind"]
            and t.ds == (row["pbs_host"], row["store"])
            # (stage 4: a pull too - the observation names a slot job run's group by its slot)
            and (row["kind"] not in ("verify", "sync") or (t.ns, t.group) == (row["ns"] or "", row["grp"] or ""))
            and t.started >= row["started_at"] - _ADOPT_SLACK
        ),
        key=lambda t: t.started,
    )
    mine = [t for t in candidates if _auth_id(t.upid) == conn["api_token_id"]]
    if mine:
        upid = mine[0].upid
        db.adopt_own_task(row["id"], upid)
        _unknown_ticks.pop(row["id"], None)
        logger.info("Conductor: own %s of unknown outcome on %s adopted as %s", row["kind"],
                    _label(row["pbs_host"], row["store"]), upid)  # fmt: skip
        return
    if candidates:
        _unknown_ticks.pop(row["id"], None)
        who = _auth_id(candidates[0].upid) or "?"
        db.finish_own_task(row["id"], ended_at=now, ok=None,
                           detail=f"{UNKNOWN}; the running task was started by another user ({who})"[:_DETAIL_MAX])  # fmt: skip
        logger.info("Conductor: own %s of unknown outcome on %s: the running one is %s's; not adopted",
                    row["kind"], _label(row["pbs_host"], row["store"]), who)  # fmt: skip
        return
    ticks = _unknown_ticks.get(row["id"], 0) + 1
    _unknown_ticks[row["id"]] = ticks
    if ticks >= UNKNOWN_TICKS:
        _unknown_ticks.pop(row["id"], None)
        db.finish_own_task(row["id"], ended_at=now, ok=False, detail=f"{UNKNOWN}; no task of it seen")
        logger.warning("Conductor: own %s of unknown outcome on %s: no task seen; closed as failed", row["kind"],
                       _label(row["pbs_host"], row["store"]))  # fmt: skip


GC_RESULT_DAYS = 35  # as far back as the timeline reaches
GC_RESULT_PER_TICK = 3
_gc_result_unreadable: set[int] = set()  # ended GCs whose result could not be read in this process: not asked again


def keep_gc_results(by_id: Mapping[int, Mapping[str, Any]], now: datetime) -> None:
    """Keep what the ended own GCs freed (`pbs.fetch_gc_result`: bytes removed and bytes still pending): a few
    per tick, the newest first - the one that just ended, and once those of the days before, as far as PBS
    still tells. Read-only; one that cannot be read is left out for this process."""
    rows = db.gcs_without_result(now - timedelta(days=GC_RESULT_DAYS), GC_RESULT_PER_TICK + len(_gc_result_unreadable))
    for row in [r for r in rows if r["id"] not in _gc_result_unreadable][:GC_RESULT_PER_TICK]:
        conn = by_id.get(row["pbs_connection_id"])
        result = None
        if conn is not None:
            try:
                result = fetch_gc_result(dict(conn), row["store"], row["upid"], timeout=task_log.SHORT_TIMEOUT)
            except Exception as exc:
                logger.info("Conductor: result of the ended GC %s unreadable (%s); what it freed stays unknown",
                            row["upid"], exc)  # fmt: skip
        if result is None:
            _gc_result_unreadable.add(row["id"])
            continue
        db.note_gc_result(row["id"], *result)


def _settle_one(
    row: Mapping[str, Any],
    running: set[tuple[str, str]],
    by_id: Mapping[int, Mapping[str, Any]],
    now: datetime,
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
    exit_text = status["exitstatus"]
    detail = str(row["detail"] or "")
    ok: bool | None
    if exit_text is None:  # PBS says it stopped but not how: no result, no alarm
        ok, detail = None, (f"{detail}: unknown" if detail else "unknown")
    elif exit_text == "OK" or exit_text.startswith("WARNINGS"):  # PBS's own reading of a task's end
        ok, detail = True, (detail or (exit_text if exit_text != "OK" else ""))
    elif detail.startswith(ABORT_PREFIX):  # Backup Sentinel aborted it: no result, and no failure to back off from
        ok, detail = None, f"{detail}: {exit_text}"
    elif "abort" in exit_text.lower():  # aborted by someone else ("abort requested - aborting task"): no failure
        ok, detail = None, exit_text
    elif row["kind"] == "gc" and any(text in exit_text.lower() for text in _GC_LOCKED):
        ok, detail = None, exit_text  # another GC held the store: nothing failed
    else:
        ok, detail = False, exit_text
    db.finish_own_task(row["id"], ended_at=status["ended"] or now, ok=ok, detail=detail[:_DETAIL_MAX])
    if ok is not None and row["kind"] == "verify" and row["grp"]:
        _keep_verify_data(row, conn, ok=ok)
    if ok is False or (ok is True and str(exit_text).startswith("WARNINGS")):
        _after_end(row, conn, ok, exit_text or "")


def _keep_verify_data(row: Mapping[str, Any], conn: Mapping[str, Any], ok: bool = True) -> bool:
    """Keep what an ended verify read, from one read of its log: per archive of its first snapshot (only of one
    that ended OK: the next verify of the group shows it as the volume's data beside its size) and volume by
    volume with time, pace and errors (`verify_result`, with the archives' sizes as PBS lists them: the
    timeline's tooltip of the ended verify). Never fails the settle; False: the log could not be read (the data
    is asked again when the next verify's card needs it, the result by `keep_verify_results`)."""
    try:
        read = task_log.verify_end(conn, row["upid"])
        if read is None:
            return False
        data, result = read
        if ok:
            db.note_own_task_verify_data(row["id"], data)
        if result.get("snapshot_time") is not None:
            try:  # the archives' sizes: one call, and without them the volumes show their data only
                for snap in fetch_group_snapshots(dict(conn), row["store"], row["ns"] or "", row["grp"]):
                    if snap["backup_time"] == result["snapshot_time"]:
                        result["sizes"] = dict(snap.get("archive_sizes") or {})
            except Exception as exc:
                logger.info("Conductor: archive sizes for verify %s unavailable (%s)", row["upid"], exc)
        db.note_own_task_verify_result(row["id"], result)
        return True
    except Exception:
        logger.exception("Conductor: what verify %s read was not kept", row["id"])
        return False


VERIFY_RESULT_DAYS = 8  # as far back as the timeline's widest span shows
VERIFY_RESULT_PER_TICK = 3
_result_unreadable: set[int] = set()  # ended verifies whose log could not be read in this process


def keep_verify_results(by_id: Mapping[int, Mapping[str, Any]], now: datetime) -> None:
    """Keep what the ended own verifies read volume by volume, for those settled without it (before this was
    kept, or their log was unreadable then): a few per tick, the newest first, as long as PBS still has their
    logs. Read-only; a log that cannot be read is left out for this process."""
    rows = db.verifies_without_result(
        now - timedelta(days=VERIFY_RESULT_DAYS), VERIFY_RESULT_PER_TICK + len(_result_unreadable)
    )
    for row in [r for r in rows if r["id"] not in _result_unreadable][:VERIFY_RESULT_PER_TICK]:
        conn = by_id.get(row["pbs_connection_id"])
        if conn is None or not _keep_verify_data(row, conn, ok=False):
            _result_unreadable.add(row["id"])


def _group_after_verify(conn: Mapping[str, Any], row: Mapping[str, Any]) -> tuple[list[int] | None, list[int]]:
    """(backup times of the group as PBS lists them now, those this verify flagged failed) - one read, short
    timeout; (None, []) when it cannot be read."""
    try:
        rows = fetch_group_snapshots(dict(conn), row["store"], row["ns"] or "", row["grp"],
                                     timeout=task_log.SHORT_TIMEOUT)  # fmt: skip
    except Exception as exc:
        logger.info("Conductor: snapshots of %s unreadable after the failed verify %s (%s)",
                    _label(row["pbs_host"], row["store"], row["ns"], row["grp"]), row["upid"], exc)  # fmt: skip
        return None, []
    times = sorted(r["backup_time"] for r in rows)
    flagged = sorted(
        r["backup_time"] for r in rows if r["verify_state"] == "failed" and r["verify_upid"] == row["upid"]
    )
    return times, flagged


def _after_end(row: Mapping[str, Any], conn: Mapping[str, Any], ok: bool | None, exit_text: str) -> None:
    """An own task that ended failed (or with warnings): the excerpt of its log is kept with it; a failed verify
    also keeps its group's snapshots (no verify of the group again until it changed: observer) and raises ONE
    alarm per task - "corrupt" when PBS flags a snapshot of the group failed by exactly this task, else the
    general one. Reading never fails the settle (task_log); the alarms carry the first error lines."""
    excerpt = task_log.pbs_excerpt(conn, row["upid"])
    if ok is not False and not task_log_excerpt.error_lines(excerpt):
        excerpt = None  # warnings without a line that names them: nothing to keep
    snapshots: list[int] | None = None
    flagged: list[int] = []
    if ok is False and row["kind"] == "verify" and row["grp"]:
        snapshots, flagged = _group_after_verify(conn, row)
    if excerpt is not None or snapshots is not None:
        try:
            db.note_own_task_log(row["id"], excerpt, snapshots)
        except Exception:
            logger.exception("Conductor: the log excerpt of own task %s was not kept", row["id"])
    if ok is not False:
        return
    lines = task_log_excerpt.notification_lines(excerpt)
    group = _label(row["pbs_host"], row["store"], row["ns"], row["grp"])
    if row["kind"] == "gc":
        _notify("gc_failed", _label(row["pbs_host"], row["store"]), exit_text, log=lines)
    elif row["kind"] == "verify" and flagged:
        # the precise alarm: PBS marks these snapshots failed by this very task (once per task)
        when = ", ".join(f"{datetime.fromtimestamp(t, UTC):%Y-%m-%d %H:%M} UTC" for t in flagged[:5])
        _notify("verify_corrupt", group, when, log=lines, task=str(row["id"]))
    elif row["kind"] == "verify":
        _notify("verify_failed", group, exit_text, log=lines, task=str(row["id"]))
    # --- stage 4: offsite ---
    elif row["kind"] == "sync":
        _notify("offsite_pull_failed", group, exit_text, log=lines)
    # --- end stage 4 ---


# --- the state's own alerts ---


def _notify_state(obs: Observation, now: datetime) -> None:
    for key in sorted(obs.verify_mismatch):
        _notify("provenance_mismatch", _label(*key))
    # a GC held on purpose for an interrupted pull (planner.pull_waits) is not overdue: no alarm for it
    gc_held = {w["ds"] for w in pull_waits(obs.state) if w["reason"] == GC_WAITS_FOR_PULL}
    for d in obs.state.datastores:
        if d.mode != MODE or not d.known or d.last_gc_end is None or d.key in gc_held:
            continue
        if now - d.last_gc_end > 2 * timedelta(days=d.gc_interval_days):
            _notify("gc_overdue", _label(*d.key), f"{d.last_gc_end:%Y-%m-%d %H:%M} UTC")
    # A protected source snapshot without an offsite copy (a pull cannot fetch it): once per snapshot, where
    # the offsite datastore is active (in dry run the readiness box only notes it).
    active = {d.key for d in obs.state.datastores if d.mode == MODE}
    for found in protected_without_copy(obs.state):  # one per offsite group and newest such snapshot
        if (found.copy.offsite[0], found.copy.offsite[1]) in active:
            _notify("protected_no_copy", _label(*found.copy.target), f"{found.newest:%Y-%m-%d %H:%M} UTC",
                    count=found.count)  # fmt: skip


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
        self._started: set[tuple[DsKey, str]] = set()
        self._launched: set[tuple[DsKey, str]] = set()  # starts PBS took (or may have: no answer) this tick
        self._prunes: dict[DsKey, int] = {}
        self._protects: dict[DsKey, int] = {}
        self._requests: dict[tuple[tuple[str, str, str, str], datetime], Mapping[str, Any]] | None = None
        self._guard_logged: set[tuple[str, Any]] = set()

    # rows

    @staticmethod
    def _key(action: Action) -> tuple:
        # (a protect/unprotect has no UPID: its snapshot tells two of one group apart)
        which = action.snapshots if action.kind in _PROTECTION_KINDS else action.upid
        return (action.kind, action.ds, action.ns, action.group, which)

    def row(self, action: Action, *, seconds: int = 0, upid: str = "", task_id: int | None = None,
            reason: str | None = None) -> None:  # fmt: skip
        key = self._key(action)
        if reason in _HOLD_REASONS:
            held = _held_rows.get(key)
            if held is not None and held[0] == reason and self.now - held[1] < _HELD_RENEW:
                _held_rows[key] = (reason, held[1], self.now)
                return  # the same hold: its row is written already
            _held_rows[key] = (reason, self.now, self.now)
        else:
            _held_rows.pop(key, None)  # it ran (or failed, or its outcome is unknown): the hold is over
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

    def _switch_holds(self, action: Action) -> bool:
        """Right before a write: the datastore's switch and the global and PBS switches, read again from the
        database (a hand-back, stop, pause or maintenance may have come since the plan). Not `active` any more:
        SWITCHED_OFF; stop, pause or maintenance of its PBS now set: HELD_BY_SWITCH; unreadable: held as well."""
        try:
            mode = db.get_conductor_datastore(*action.ds).get("mode")
            pause, stopped, maintenance = observer._switches(self.now)
        except Exception:
            logger.exception("Conductor: switches unreadable; %s on %s not carried out", action.kind,
                             _label(*action.ds))  # fmt: skip
            self.row(action, reason=RECHECK_FAILED)
            return True
        if mode != MODE:
            self.row(action, reason=SWITCHED_OFF)
            return True
        held_until = [u for u in (pause, maintenance.get(action.ds[0])) if u is not None and u > self.now]
        if stopped or held_until:
            self.row(action, reason=HELD_BY_SWITCH)
            return True
        return False

    def _held(self, kind: str, action: Action) -> bool:
        until = _permission_held.get((kind, action.ds))
        if until is not None and self.now < until:
            self.row(action, reason=PERMISSION_HELD)
            return True
        _permission_held.pop((kind, action.ds), None)
        return False

    def running(self, host: str, conn: Mapping[str, Any]) -> list[dict[str, Any]] | None:
        """What runs on the PBS now, asked once per host per tick through a connection that may list every
        user's tasks; None when it cannot be read or the connection sees only its own tasks."""
        if host not in self._running:
            try:
                if not may_list_all_tasks(dict(conn)):
                    logger.warning("Conductor: %s on PBS %s may not list all tasks (Sys.Audit on /system/tasks);"
                                   " nothing started there", conn.get("name", conn["id"]), host)  # fmt: skip
                    self._running[host] = None
                else:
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
                # a protection's provenance: the source namespace it follows
                **(
                    {"src_host": action.src[0], "src_store": action.src[1], "src_ns": action.src_ns}
                    if action.kind in _PROTECTION_KINDS and action.src
                    else {}
                ),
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
            _permission_held[(_HOLD_KIND.get(kind, kind), action.ds)] = self.now + PERMISSION_HOLD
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
        upid = own["upid"]
        try:
            pbs_write.abort_task(conn, upid, auth_id=str(conn["api_token_id"]))
        except ValueError as exc:  # the writer refuses: not a verify, or not started by this token
            if upid not in _abort_logged:
                _abort_logged[upid] = self.now
                logger.error("Conductor: abort of %s refused by the writer, not aborted: %s", upid, exc)
            return False
        except APIError as exc:
            if upid not in _abort_logged:
                _abort_logged[upid] = self.now
                logger.warning("Conductor: abort of %s failed: %s", upid, short(exc))
            return False
        try:
            db.note_own_task(own["id"], detail)
        except Exception:
            logger.exception("Conductor: abort of %s sent but not noted", upid)
        return True

    def _sent_already(self, own: Mapping[str, Any]) -> bool:
        if str(own["detail"] or "").startswith(ABORT_PREFIX):
            logger.debug("Conductor: abort of %s was sent already", own["upid"])
            return True
        return False

    def abort_on_stop(self) -> None:
        """Global stop: every own OPEN verify, whatever its datastore's mode now (stop ends what Backup Sentinel
        started), once - the detail remembers it. Never a GC."""
        for upid, own in sorted(self.own.items(), key=lambda item: item[1]["id"]):
            if own["kind"] != "verify" or self._sent_already(own):
                continue
            action = Action(kind="abort", ds=(own["pbs_host"], own["store"]), ns=own["ns"], group=own["grp"],
                            upid=upid, reason=GLOBAL_STOP)  # fmt: skip
            if self._send_abort(own, STOP_DETAIL):
                self.row(action, task_id=own["id"])

    def abort(self, action: Action) -> None:
        """A planner abort: only a task the observation shows running, ours and not a GC, with an own open row."""
        task = next((t for t in self.obs.state.tasks if t.upid == action.upid), None)
        own = self.own.get(action.upid)
        if task is None or not task.ours or task.kind == "gc" or own is None or own["kind"] == "gc":
            self._guard(("abort", action.upid), f"abort of {action.upid} refused: not an own running verify")
            self.row(action, reason=NOT_ABORTABLE)
            return
        if self._sent_already(own):
            self.row(action, task_id=own["id"], reason=ABORT_SENT)
            return
        if self._send_abort(own, f"{ABORT_PREFIX}: {action.reason}"[:_DETAIL_MAX]):
            self.row(action, task_id=own["id"])
        else:
            self.row(action, task_id=own["id"], reason=ABORT_FAILED)

    # starts

    def _beside(self, kind: str, action: Action, running: list[dict[str, Any]]) -> str | None:
        """The reason a start must wait for another task of the datastore (as the planner): one of verify/GC per
        datastore - on the fresh read and among the starts of this very tick - and no GC while a prune runs."""
        store = action.ds[1]
        beside = {"gc": (("verify", VERIFY_RUNNING), ("prune", PRUNE_RUNNING)), "verify": (("gc", GC_RUNNING),)}
        for other, reason in beside[kind]:
            if (action.ds, other) in self._launched or any(t["kind"] == other and t["store"] == store for t in running):
                logger.info("Conductor: a %s runs on %s; no %s started", other, _label(*action.ds), kind)
                return reason
        return None

    def start(self, action: Action) -> None:
        kind = _START_KINDS[action.kind]
        host, store = action.ds
        if (action.ds, kind) in self._started:
            self._guard((kind, action.ds), f"a second {kind} start on {host}/{store} in one tick held back")
            self.row(action, reason=GUARD_ONE_START)
            return
        if self._held(kind, action):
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
        blocked = self._beside(kind, action, running)
        if blocked:
            self.row(action, reason=blocked)
            return
        if self._switch_holds(action):
            return
        self._started.add((action.ds, kind))  # also a refused one: one attempt of each kind per tick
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
                self._launched.add((action.ds, kind))
                self.row(action, reason=ALREADY_RUNNING)
                return
            if _unknown(exc):  # PBS may have started it: open, without UPID, settled by what is observed next
                logger.warning("Conductor: start of %s on %s: no answer (%s); outcome unknown", kind,
                               _label(host, store, action.ns, action.group), exc)  # fmt: skip
                self._launched.add((action.ds, kind))
                task_id = self.record(kind, action, conn, detail=UNKNOWN, snapshot=snapshot)
                self.row(action, task_id=task_id, reason=OUTCOME_UNKNOWN)
                return
            self.failed(action, kind, conn, exc, snapshot=snapshot)
            return
        self._launched.add((action.ds, kind))
        task_id = self.record(kind, action, conn, upid, snapshot=snapshot)
        seconds = dryrun.expected_seconds(action, self.obs.state, self.obs)
        if kind == "verify":  # what the estimate assumed: the datastore's pace is learned from it
            db.note_own_task_estimate(task_id, dryrun.verify_estimate(action, self.obs.state)[1])
            state = self.obs.state  # and how many snapshots it checks: counted once, here (the card reads it)
            store = next((d for d in state.datastores if d.key == action.ds), None)
            group = state.snaps.get((*action.ds, action.ns, action.group))
            db.note_own_task_snapshots(task_id, verify_count(action, group, store, state.now))
        self.row(action, seconds=seconds, upid=upid, task_id=task_id)

    def prune(self, action: Action) -> None:
        host, store = action.ds
        if self._prunes.get(action.ds, 0) >= MAX_PRUNES_PER_DATASTORE:
            self._guard(("prune", action.ds), f"more than {MAX_PRUNES_PER_DATASTORE} prunes on {host}/{store}")
            self.row(action, reason=GUARD_PRUNE_LIMIT)
            return
        if self._held("prune", action):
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
        if self._switch_holds(action):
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
                self.row(action, task_id=task_id, reason=OUTCOME_UNKNOWN)
                return
            self.failed(action, "prune", conn, exc, keep=keep)
            return
        task_id = self.record("prune", action, conn, ended=True, ok=True, keep=keep)
        self.row(action, task_id=task_id)

    def _live_flag_allows(self, action: Action, conn: Mapping[str, Any], snapshot: datetime) -> bool:
        """The live flag decides, not the listing: a protect only of a copy PBS shows unprotected now (one
        already protected is left alone and NOT recorded - a human's protection never becomes Backup Sentinel's);
        an unprotect only while the SOURCE (read through its own PBS's connection) shows a live `false`.
        Unreadable: nothing. A live `true` holds the action for `_LIVE_HOLD` without asking again (the planner
        plans it every minute; the hold only delays, never adds, a write)."""
        key = self._key(action)
        remembered = _live_held.get(key)
        if remembered is not None and self.now - remembered[1] < _LIVE_HOLD:
            self.row(action, reason=remembered[0])
            return False
        _live_held.pop(key, None)
        if action.kind == "protect":
            where, read_conn = (action.ds[1], action.ns, action.group), conn
        else:
            read_conn = self.by_host.get(action.src[0]) if action.src else None
            if read_conn is None:
                self.row(action, reason=NO_CONNECTION)
                return False
            where = (action.src[1], action.src_ns, action.group)  # a pull keeps the group's type and id
        try:
            live = fetch_snapshot_protected(dict(read_conn), *where, snapshot)
        except Exception as exc:
            logger.warning("Conductor: protection of %s@%s unreadable (%s); %s not carried out",
                           _label(*where), f"{snapshot:%Y-%m-%d %H:%M}", exc, action.kind)  # fmt: skip
            self.row(action, reason=RECHECK_FAILED)
            return False
        if live:
            reason = ALREADY_PROTECTED if action.kind == "protect" else SOURCE_STILL_PROTECTED
            _live_held[key] = (reason, self.now)
            self.row(action, reason=reason)
            return False
        return True

    def protection(self, action: Action) -> None:
        """Protect or unprotect ONE snapshot (synchronous; nothing it waits for, see the module docstring)."""
        host, store = action.ds
        if len(action.snapshots) != 1:
            self._guard((action.kind, action), f"{action.kind} of {action.group} names no single snapshot")
            self.row(action, reason=UNSUPPORTED)
            return
        if self._protects.get(action.ds, 0) >= MAX_PROTECTS_PER_DATASTORE:
            self._guard(("protect", action.ds), f"more than {MAX_PROTECTS_PER_DATASTORE} protections on {host}/{store}")
            self.row(action, reason=GUARD_PROTECT_LIMIT)
            return
        if self._held("protect", action):
            return
        conn = self._conn(action)
        if conn is None:
            return
        snapshot = action.snapshots[0]
        request = None
        if action.reason in (REQUESTED, REQUEST_OVER):  # a backup on request: the flag of its own snapshot
            request = self._request_flag_allows(action, conn, snapshot)
            if request is None:
                return
        elif not self._live_flag_allows(action, conn, snapshot):
            return
        if self._switch_holds(action):
            return
        self._protects[action.ds] = self._protects.get(action.ds, 0) + 1
        try:
            pbs_write.set_protected(conn, store, action.ns, action.group, snapshot, action.kind == "protect")
        except (APIError, ValueError) as exc:
            if _unknown(exc):  # PBS may have done it: no result; the next listing tells
                logger.warning("Conductor: %s of %s@%s: no answer (%s); outcome unknown", action.kind,
                               _label(host, store, action.ns, action.group), f"{snapshot:%Y-%m-%d %H:%M}", exc)  # fmt: skip
                task_id = self.record(action.kind, action, conn, ended=True, ok=None, detail=UNKNOWN, snapshot=snapshot)
                self.row(action, task_id=task_id, reason=OUTCOME_UNKNOWN)
                return
            self.failed(action, action.kind, conn, exc, snapshot=snapshot)
            return
        task_id = self.record(action.kind, action, conn, ended=True, ok=True, snapshot=snapshot)
        self.row(action, task_id=task_id)
        if request is not None:
            try:
                if action.kind == "protect":
                    db.mark_request_protected(request["id"], self.now)
                else:
                    release = "manual" if request["release_asked_at"] is not None else "expired"
                    db.release_backup_request(request["id"], at=self.now, release=release)
            except Exception:  # the next plan sees the flag and `backup_request.tend` settles the row
                logger.exception("Conductor: request %s not updated after its %s", request["id"], action.kind)

    def _request_flag_allows(
        self, action: Action, conn: Mapping[str, Any], snapshot: datetime
    ) -> Mapping[str, Any] | None:
        """The request whose snapshot this protect / unprotect is for, when the write is to be sent; None when
        not. The live flag on the snapshot's own datastore decides: a protect only while it shows `false` (one
        that is set already is a human's - unless an own protect of unknown outcome set it - and is never
        removed by Backup Sentinel), an unprotect only while it shows `true` (already gone: the protection is
        over without a write). Unreadable: nothing."""
        key = (action.ds[0], action.ds[1], action.ns, action.group)
        if self._requests is None:
            self._requests = {
                ((r["pbs_host"], r["store"], r["ns"] or "", r["grp"]), r["snapshot_time"]): r
                for r in db.request_protections()
            }
        request = self._requests.get((key, snapshot))
        if request is None:  # over since the plan
            self.row(action, reason=REQUEST_GONE)
            return None
        target = f"{_label(*key)}@{snapshot:%Y-%m-%d %H:%M}"
        try:
            live = fetch_snapshot_protected(dict(conn), action.ds[1], action.ns, action.group, snapshot)
        except Exception as exc:
            logger.warning("Conductor: protection of %s unreadable (%s); %s not carried out", target, exc, action.kind)
            self.row(action, reason=RECHECK_FAILED)
            return None
        if action.kind == "protect" and live:
            # ours: an own protect of unknown outcome, or one that succeeded and could not be marked
            if (key, snapshot) in self.obs.state.own_unknown or (key, snapshot) in self.obs.state.own_protected:
                db.mark_request_protected(request["id"], self.now)
            else:
                db.release_backup_request(request["id"], at=self.now, release="foreign")
                logger.info("Conductor: %s is protected already, not by Backup Sentinel; left as it is", target)
            self.row(action, reason=ALREADY_PROTECTED)
            return None
        if action.kind == "unprotect" and not live:
            release = "manual" if request["release_asked_at"] is not None else "expired"
            db.release_backup_request(request["id"], at=self.now, release=release)
            return None
        return request

    def request_notes(self) -> None:
        """The comment of a backup on request goes into its snapshot's notes, once, as a line of its own under
        what is there (the first line stays the guest's name PVE or `name_snapshots` wrote: the listing reads the
        name from it). Notes still empty and no name known: left for the next tick.
        Like `name_snapshots`: on datastores switched to `active`, never under a stop, a pause or a PBS's
        maintenance; the live notes are read right before the write. Not a task, no decision row."""
        todo = db.request_notes()
        state = self.obs.state
        if not todo or state.global_stopped or not self.by_id:
            return
        pause, stopped, maintenance = observer._switches(self.now)
        if stopped or (pause is not None and pause > self.now):
            return
        resting = {h for h, until in maintenance.items() if until is None or until > self.now}
        names = guest_names.by_place(state)
        for request in todo:
            host, store, ns, group = key = (request["pbs_host"], request["store"], request["ns"] or "",
                                            request["grp"])  # fmt: skip
            at = request["snapshot_time"]
            conn = self.by_host.get(host)
            if conn is None or host in resting or _note_held.get((host, store), self.now) > self.now:
                continue
            if not any(s.time == at and s.ended is not None for s in state.snaps.get(key, ())):
                # not listed yet (the listing lags) - or gone: given up after a day
                if state.snaps.get(key) and self.now - (request["ended_at"] or self.now) >= NOTES_GIVE_UP:
                    db.mark_request_notes(request["id"], self.now)
                continue
            if db.get_conductor_datastore(host, store).get("mode") != MODE:
                continue
            target = f"{_label(*key)}@{at:%Y-%m-%d %H:%M}"
            comment = " ".join(str(request["comment"]).split())
            try:
                live = fetch_snapshot_notes(dict(conn), store, ns, group, at).strip()
                if comment not in live.splitlines():
                    above = live or " ".join(str(names(key) or "").split())
                    if not above:
                        continue
                    room = pbs_write.MAX_NOTES_LINES - len(above) - 1
                    if room >= min(len(comment), 20):  # what is there is never cut; no room: no comment
                        pbs_write.set_notes(conn, store, ns, group, at, f"{above}\n{comment[:room]}", lines=True)
                    else:
                        logger.info("Conductor: no room for the comment in the notes of %s; left as they are", target)
            except Exception as exc:
                if isinstance(exc, APIError) and exc.status == 403:
                    _note_held[(host, store)] = self.now + PERMISSION_HOLD
                    readiness.reset()
                logger.warning("Conductor: comment of %s not written (%s)", target, short(exc))
                if isinstance(exc, ValueError):  # refused before it was sent: asking again changes nothing
                    db.mark_request_notes(request["id"], self.now)
                continue
            db.mark_request_notes(request["id"], self.now)

    def name_snapshots(self) -> None:
        """Snapshots without a comment get their guest's name (`snapshot_notes`): on datastores switched to
        `active`, never under a stop, a pause or a PBS's maintenance, and only where the live notes are empty
        right now - a comment someone wrote is never replaced. Not a task, no decision row: one log line per
        write. The stored listing takes the name at once, so nothing is asked twice."""
        state = self.obs.state
        active = [d.key for d in state.datastores if d.mode == MODE and d.known]
        if state.global_stopped or not active or not self.by_id:
            return
        pause, stopped, maintenance = observer._switches(self.now)
        if stopped or (pause is not None and pause > self.now):
            return
        resting = {h for h, until in maintenance.items() if until is None or until > self.now}
        active = [k for k in active if k[0] not in resting and _note_held.get(k, self.now) <= self.now]
        hosts = {i: job_view.pbs_host(c["api_url"]) for i, c in self.by_id.items()}
        todo = snapshot_notes.wanted(
            db.list_unnamed_snapshots(list(hosts)),
            hosts,
            active,
            guest_names.by_place(state),
            lambda key, at: (key, at) in _note_tried,
        )
        for item in todo:
            host, store, ns, group = item.key
            conn = self.by_host.get(host)
            if conn is None or _note_held.get((host, store), self.now) > self.now:
                continue
            if db.get_conductor_datastore(host, store).get("mode") != MODE:  # handed back since the plan
                continue
            _note_tried[(item.key, item.time)] = self.now
            target = f"{_label(host, store, ns, group)}@{item.time:%Y-%m-%d %H:%M}"
            try:
                live = fetch_snapshot_notes(dict(conn), store, ns, group, item.time)
                if live.strip():  # named since the listing: the listing learns it, nothing is written
                    name = guest_name_from_notes(live)
                else:
                    pbs_write.set_notes(conn, store, ns, group, item.time, item.name)
                    name = item.name
            except Exception as exc:
                if isinstance(exc, APIError) and exc.status == 403:
                    _note_held[(host, store)] = self.now + PERMISSION_HOLD
                    readiness.reset()
                logger.warning("Conductor: notes of %s not written (%s)", target, short(exc))
                continue
            if name:
                db.set_snapshot_guest_name(item.pbs_ids, store, ns, group, int(item.time.timestamp()), name)
            _note_tried.pop((item.key, item.time), None)

    def attempt(self, action: Action) -> None:
        try:
            # --- stage 4: offsite --- pulls and aborts of own pulls
            if sync_exec.handles(action, self):
                return sync_exec.attempt(self, action)
            # --- end stage 4 ---
            if action.kind == "abort":
                self.abort(action)
            elif action.kind in _START_KINDS:
                self.start(action)
            elif action.kind == "prune":
                self.prune(action)
            elif action.kind in _PROTECTION_KINDS:
                self.protection(action)
            else:
                self._guard(("kind", action.kind), f"{action.kind} is not carried out in stage 2")
                self.row(action, reason=UNSUPPORTED)
        except Exception:  # one action's failure never stops the others
            logger.exception("Conductor: %s on %s failed", action.kind, _label(*(action.ds or ())))


def act(actions: list[Action], obs: Observation, now: datetime) -> None:
    """Carry out one tick's actions (see the module docstring). Never raises."""
    try:
        conns = db.list_pbs_connections()
    except Exception:
        logger.exception("Conductor: PBS connections unreadable; nothing carried out")
        return
    # --- stage 3: the backups of clusters in `active` (backup_exec never raises; in a try all the same) ---
    backups = [a for a in actions if a.kind == "start_backup" and a.cluster_id is not None and a.ds]
    try:
        backup_exec.act(backups, obs, now)
    except Exception:
        logger.exception("Conductor: the backups failed")
    actions = [a for a in actions if a not in backups]  # a backup of no cluster stays here: "unsupported"
    # --- end stage 3 ---
    try:
        settle(obs, now, conns)
    except Exception:
        logger.exception("Conductor: settling own tasks failed")
    try:
        _notify_state(obs, now)
    except Exception:
        logger.exception("Conductor: notifications failed")
    try:
        _forget_held(now)
        run = _Run(obs, now, conns)
    except Exception:
        logger.exception("Conductor: own tasks unreadable; nothing carried out")
        return
    if obs.state.global_stopped:
        try:
            run.abort_on_stop()
        except Exception:
            logger.exception("Conductor: aborting on stop failed")
    # --- stage 4: offsite --- stop ends own pulls; overdue groups; idle slot jobs of routes no longer active
    try:
        sync_exec.on_tick(run)
    except Exception:
        logger.exception("Conductor: offsite tick failed")
    # --- end stage 4 ---
    for action in [a for a in actions if a.kind == "abort"] + [a for a in actions if a.kind != "abort"]:
        run.attempt(action)
    try:
        run.name_snapshots()
    except Exception:
        logger.exception("Conductor: naming snapshots failed")
    try:
        run.request_notes()
    except Exception:
        logger.exception("Conductor: writing the comments of requested backups failed")
    try:
        db.insert_conductor_decisions(run.rows)
    except Exception:
        logger.exception("Conductor: %d decision row(s) of the executor not written", len(run.rows))
