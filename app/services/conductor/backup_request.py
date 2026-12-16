"""Backups on request ("Jetzt sichern"): one backup of one guest, asked for by an admin.

A request is a row (`db_backup_requests`); the planner makes its guest the first backup candidate
(`planner.requested`), `backup_exec` starts that backup with the request's id on its own task, and this module
keeps the request's own state in step with what happened - once per tick (`tend`, called by `backup_exec.act`
after the own backups were settled, and never raising):

1. the request's backup ended: OK -> the request is done and the snapshot it made is read from the vzdump log
   (the archive line names it in UTC; unreadable: asked again for REQUEST_SNAPSHOT_WAIT, then left without) and
   stored with the end of its protection (`protect_days`, 0 = none); the node was busy / PVE started nothing /
   Backup Sentinel aborted it on a stop -> the request stays open and is planned again; anything else -> failed,
   with a notification. No retry of a failed request: the operator is waiting and decides.
2. an open request past `expires_at` without a running backup -> expired, with a notification.
3. a protection that ends without a write (`protection_ends`, pure): never set in time, ended early before it
   was set, the flag set or removed by a human, the snapshot gone.

The protect and the unprotect themselves are planned (`planner._plan_protection`) and carried out by the
executor (`executor.protection`), the comment is written by `executor.request_notes`.

The web side: `create`, `withdraw`, `release` (rules, no I/O beyond the database) and `box` (what the guest's row
shows).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db
from app.services import notifications, pve_tasks, vzdump_log
from app.services.conductor.model import GroupKey, State

logger = logging.getLogger(__name__)

PROTECT_DAYS_DEFAULT = 7
PROTECT_DAYS_MAX = 365
COMMENT_MAX = 200
NOW_EXPIRES = timedelta(hours=24)  # a request "now" that did not start within this is over
SHOWN_DAYS = 7  # the guest's box lists the requests of this many days (and every one still protected)
# A snapshot of a done request not listed this long after the backup is gone (the listing lags an hour).
GONE_AFTER = timedelta(hours=6)
# A flag Backup Sentinel set that the listing shows unset: a human removed it - believed only this long after
# the own write (a listing read before the write but stored after it would show the old flag).
FOREIGN_AFTER = timedelta(hours=3)
REQUEST_SNAPSHOT_WAIT = timedelta(hours=1)

# How an ended own backup leaves its request open (the prefixes of `conductor_tasks.detail`).
_STAYS_OPEN = ("node_busy", "not_started", "aborted")
_REFUSED = "not_started: refused by PVE"  # a 4xx to the start: asking again gets the same answer


def _stays_open(detail: str) -> bool:
    """The ended backup was no attempt (the node was busy, nothing started, it was stopped): the request stays
    open and is planned again - but not after PVE refused the start."""
    return detail.startswith(_STAYS_OPEN) and not detail.startswith(_REFUSED)


_DETAIL_MAX = 200


def _group(row: Mapping[str, Any]) -> GroupKey:
    return (row["pbs_host"], row["store"], row["ns"] or "", row["grp"])


def snapshot_time(lines: list[str]) -> datetime | None:
    """The snapshot a vzdump made, from its log's archive line (`... archive 'vm/100/2026-12-16T13:02:11Z'`)."""
    for line in lines:
        found = vzdump_log.PBS_ARCHIVE_RE.search(line)
        if found:
            return datetime.strptime(found["ts"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    return None


def _read_snapshot(task: Mapping[str, Any], clusters: Mapping[int, Mapping[str, Any]]) -> datetime | None:
    cluster = clusters.get(task["cluster_id"])
    if cluster is None or not task.get("upid"):
        return None
    node = task.get("node") or pve_tasks.upid_node(task["upid"]) or ""
    try:
        return snapshot_time(pve_tasks.task_log(cluster, node, task["upid"]))
    except Exception as exc:
        logger.info("Conductor: log of requested backup %s unreadable (%s); its snapshot is asked again",
                    task["upid"], exc)  # fmt: skip
        return None


def _store_snapshot(request: Mapping[str, Any], task: Mapping[str, Any], at: datetime) -> None:
    days = int(request["protect_days"] or 0)
    ended = task.get("ended_at") or at
    db.set_backup_request_snapshot(
        request["id"],
        pbs_host=task["pbs_host"],
        store=task["store"],
        ns=task["ns"] or "",
        grp=task["grp"],
        snapshot_time=at,
        protect_until=ended + timedelta(days=days) if days > 0 else None,
    )


def _notify(kind: str, request: Mapping[str, Any], clusters: Mapping[int, Mapping[str, Any]], detail: str,
            log: str = "") -> None:  # fmt: skip
    try:
        from app.services.conductor import guest_names

        cluster = clusters.get(request["cluster_id"]) or {}
        subject = f"{cluster.get('name') or request['cluster_id']}/{request['vmid']}"
        notifications.notify_conductor(
            kind, subject, f"{request['id']}: {detail}" if detail else str(request["id"]), log=log,
            guest=lambda: guest_names.of_cluster(int(request["cluster_id"])).get(int(request["vmid"]), ""),
        )  # fmt: skip
    except Exception:  # a notification never stops the tick
        logger.exception("Conductor: notification %s for request %s failed", kind, request["id"])


def _task_ended(request: Mapping[str, Any], task: Mapping[str, Any], clusters: Mapping[int, Mapping[str, Any]],
                now: datetime) -> None:  # fmt: skip
    """Step 1 of the module docstring for one open request whose own backup has ended."""
    detail = str(task.get("detail") or "")
    ended = task.get("ended_at") or now
    if task["ok"] is True:
        if not db.end_backup_request(request["id"], outcome="ok", at=ended):
            return
        at = _read_snapshot(task, clusters)
        if at is not None:
            _store_snapshot(request, task, at)
        logger.info("Conductor: the requested backup of guest %s is done (request %s)", request["vmid"], request["id"])
        return
    if _stays_open(detail):
        return  # no attempt was made (or it was stopped): planned again while the request is open
    if not db.end_backup_request(request["id"], outcome="failed", at=ended, detail=detail[:_DETAIL_MAX]):
        return
    logger.warning("Conductor: the requested backup of guest %s failed (request %s): %s", request["vmid"],
                   request["id"], detail)  # fmt: skip
    _notify("backup_request_failed", request, clusters, detail, log=str(task.get("log_excerpt") or ""))


def protection_ends(state: State, since: Mapping[int, datetime]) -> list[tuple[int, str]]:
    """(request id, what) for every protection that ends WITHOUT a write, or is found to be ours (pure).
    `since`: request id -> when its protect succeeded, else when its backup ended. `what`:

    - `adopt`: the listing shows the flag after an own protect of unknown outcome - it is ours;
    - `foreign`: the flag is set and not by us, or ours was removed by a human - nothing of ours to remove;
    - `never`: no protect succeeded before the time was over; `manual`: ended early before it was set;
    - `expired` / `manual`: ours, the time is over (or ended early) and the flag is gone already;
    - `gone`: the snapshot is not listed (any more) although its datastore is read."""
    known = {d.key for d in state.datastores if d.known and d.mode == "active"}
    out: list[tuple[int, str]] = []
    for (key, at), p in sorted(state.request_protect.items(), key=lambda item: item[1].request_id):
        over = p.release_now or state.now >= p.until
        ended_as = "manual" if p.release_now else "expired"
        if (key[0], key[1]) not in known:
            # not read, or not conducted (a dry run lays its virtual writes over the flags): only what the
            # clock alone decides
            if over and not p.own:
                out.append((p.request_id, "manual" if p.release_now else "never"))
            continue
        snap = next((s for s in state.snaps.get(key, ()) if s.time == at and s.ended is not None), None)
        begun = since.get(p.request_id)
        if snap is None:
            # gone only while the group's other snapshots are listed (a listing without the whole group may
            # be a partial read) - or once the time is over anyway
            listed = bool(state.snaps.get(key))
            if begun is not None and state.now - begun >= GONE_AFTER and (listed or over):
                out.append((p.request_id, "gone"))
            elif over and not p.own:
                out.append((p.request_id, "manual" if p.release_now else "never"))
            continue
        if not p.own:
            if snap.protected is True:
                ours = (key, at) in state.own_unknown or (key, at) in state.own_protected
                out.append((p.request_id, "adopt" if ours else "foreign"))
            elif over:
                out.append((p.request_id, "manual" if p.release_now else "never"))
        elif snap.protected is False:
            if over:
                out.append((p.request_id, ended_as))
            elif begun is not None and state.now - begun >= FOREIGN_AFTER:
                out.append((p.request_id, "foreign"))
    return out


def tend(state: State | None, now: datetime, clusters: Mapping[int, Mapping[str, Any]]) -> None:
    """Keep the requests in step with what happened (see the module docstring). Never raises."""
    try:
        _tend(state, now, clusters)
    except Exception:
        logger.exception("Conductor: the backups on request could not be tended")


def _tend(state: State | None, now: datetime, clusters: Mapping[int, Mapping[str, Any]]) -> None:
    open_requests = db.open_backup_requests()
    tasks = db.own_tasks_by_id([r["task_id"] for r in open_requests if r["task_id"]]) if open_requests else {}
    holds: dict[int, str] | None = None
    gone = {(g.cluster_id, g.vmid) for g in state.guests if g.gone} if state is not None else set()
    for request in open_requests:
        task = tasks.get(request["task_id"]) if request["task_id"] else None
        if task is not None and task["ended_at"] is None:
            continue  # its backup runs
        if task is not None and task.get("request_id") == request["id"]:
            _task_ended(request, task, clusters, now)
            if task["ok"] is True or not _stays_open(str(task.get("detail") or "")):
                continue
        if (request["cluster_id"], request["vmid"]) in gone:
            # the guest left PVE: nothing to back up, nothing to announce
            if db.end_backup_request(request["id"], outcome="withdrawn", at=now, detail="guest_gone"):
                logger.info("Conductor: request %s withdrawn, guest %s is no longer in PVE", request["id"],
                            request["vmid"])  # fmt: skip
            continue
        if now >= request["expires_at"]:
            if holds is None:
                holds = _holds(state, why_expired=True)
            why = holds.get(request["id"], "")
            if db.end_backup_request(request["id"], outcome="expired", at=now, detail=why or "expired"):
                logger.warning("Conductor: request %s for guest %s expired unstarted (%s)", request["id"],
                               request["vmid"], why or "no reason known")  # fmt: skip
                _notify("backup_request_expired", request, clusters, _hold_text(why))
    # a done request whose snapshot the log did not give yet
    pending = db.request_snapshots_pending(now - REQUEST_SNAPSHOT_WAIT)
    if pending:
        done = db.own_tasks_by_id([r["task_id"] for r in pending if r["task_id"]])
        for request in pending:
            task = done.get(request["task_id"])
            at = _read_snapshot(task, clusters) if task is not None else None
            if at is not None:
                _store_snapshot(request, task, at)
    if state is None or not state.request_protect:
        return
    rows = {r["id"]: r for r in db.request_protections()}
    since = {i: r["protected_at"] or r["ended_at"] for i, r in rows.items()}
    for request_id, what in protection_ends(state, since):
        if request_id not in rows:
            continue
        if what == "adopt":
            db.mark_request_protected(request_id, now)
        else:
            db.release_backup_request(request_id, at=now, release=what)
            logger.info("Conductor: the protection of request %s is over (%s)", request_id, what)


def _hold_text(why: str) -> str:
    """The words for a wait reason in a notification ("" for none or the bare "expired")."""
    if not why or why == "expired":
        return ""
    from app.i18n import t

    return t(f"backup_request.hold.{why}")


def _holds(state: State | None, *, why_expired: bool = False) -> dict[int, str]:
    if state is None:
        return {}
    from app.services.conductor import planner

    try:
        return planner.request_holds(state, why_expired=why_expired)
    except Exception:
        logger.exception("Conductor: why the requests wait could not be told")
        return {}


def _refusals(cluster_id: int, rows: list[dict[str, Any]]) -> dict[int, str]:
    """vmid -> why the executor last did not start the guest's backup, for the guests with an open request
    (its newest decision since the request; none when that one started)."""
    opened = [r for r in rows if r["outcome"] is None]
    if not opened:
        return {}
    from app.services.conductor import backup_exec, timeline_view

    out: dict[int, str] = {}
    try:
        decisions = db.list_backup_decisions(cluster_id, min(r["requested_at"] for r in opened))
        for request in opened:
            mine = [d for d in decisions if d["grp"].rpartition("/")[2] == str(request["vmid"])
                    and d["decided_at"] >= request["requested_at"]]  # fmt: skip
            reason = mine[-1]["reason"] if mine else ""
            code = reason.partition(":")[0]
            if code in backup_exec.REASONS:
                out[request["vmid"]] = timeline_view.reason_text("start_backup", code, active=True)
    except Exception:
        logger.exception("Conductor: why a requested backup did not start could not be read")
    return out


def current(cluster_id: int, vmid: int, now: datetime) -> dict[str, Any] | None:
    """The guest's open request that counts now, read fresh (the executor's check right before a start)."""
    for request in db.open_backup_requests(cluster_id):
        if request["vmid"] == vmid and request["not_before"] <= now < request["expires_at"]:
            return request
    return None


# --- the web side: asking, withdrawing, ending a protection; what the guest's row shows ---------------------

# Why no request can be made (i18n: backup_request.refused.<reason>), checked in this order.
REFUSALS = ("cluster_off", "no_state", "guest_gone", "template", "excluded", "no_target", "open_request",
            "datastore_off")  # fmt: skip


class Refused(Exception):
    """A request cannot be made; `reason` is one of REFUSALS."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def comment_text(value: object) -> str:
    """One line of at most COMMENT_MAX characters, without control characters (each becomes a space)."""
    text = " ".join("".join(c if ord(c) >= 32 and ord(c) != 127 else " " for c in str(value or "")).split())
    return text[:COMMENT_MAX]


def _state() -> State | None:
    from app.services.conductor import engine

    return engine.last_state()


def _night(cluster_id: int, now: datetime) -> tuple[bool, datetime, datetime]:
    """(inside the night window now, the start of the night a request "tonight" is for, that night's end): the
    current night while it is open, else the next one. Read fresh from the settings (`backup_exec.night_now`'s
    rule)."""
    from zoneinfo import ZoneInfo

    from app.config import DEFAULT_TIMEZONE
    from app.services.conductor import app_defaults, observer
    from app.services.conductor import settings as chain

    stored = db.get_conductor_cluster(cluster_id)
    app = app_defaults.load()
    start = observer._hhmm(chain._hhmm(chain.resolve_cluster_value("start_time", stored, app).value))
    end = observer._hhmm(chain._hhmm(chain.resolve_cluster_value("night_end", stored, app).value))
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    begun = observer.day_start(now, tz, start)
    if now < observer.night_end_after(begun, tz, end):
        return True, begun, observer.night_end_after(begun, tz, end)
    upcoming = observer.day_start(now + timedelta(hours=24), tz, start)
    return False, upcoming, observer.night_end_after(upcoming, tz, end)


def _is_template(cluster_id: int, vmid: int) -> bool:
    """Whether the guest is a template as last synced (PVE backs none up; the start checks it live as well)."""
    try:
        return db.guest_is_template(cluster_id, vmid)
    except Exception:
        return False


def refusal(cluster: Mapping[str, Any], vmid: int, *, writes: bool, state: State | None = None) -> str | None:
    """Why no request can be made for the guest now (None: one can). `writes`: a protection or a comment is
    asked - Backup Sentinel writes those on the guest's target datastore, which must be `active` for it."""
    cid = int(cluster["id"])
    if db.get_conductor_cluster(cid).get("mode") != "active":
        return "cluster_off"
    state = state if state is not None else _state()
    if state is None:
        return "no_state"
    guest = next((g for g in state.guests if g.cluster_id == cid and g.vmid == vmid), None)
    if guest is None or guest.gone:
        return "guest_gone"
    if _is_template(cid, vmid):
        return "template"
    if not guest.plan.backup:
        return "excluded"
    if guest.target is None:
        return "no_target"
    if any(r["vmid"] == vmid for r in db.open_backup_requests(cid)):
        return "open_request"
    if writes and db.get_conductor_datastore(guest.target[0], guest.target[1]).get("mode") != "active":
        return "datastore_off"
    return None


def create(cluster: Mapping[str, Any], vmid: int, *, run: str, comment: str, protect_days: int, actor: str,
           now: datetime) -> int:  # fmt: skip
    """Store a request for the guest; returns its id. Raises `Refused`. A request "tonight" made while the
    night window is open is one for now."""
    cid = int(cluster["id"])
    comment = comment_text(comment)
    days = max(0, min(int(protect_days), PROTECT_DAYS_MAX))
    reason = refusal(cluster, vmid, writes=bool(days or comment))
    if reason is not None:
        raise Refused(reason)
    in_night, night_start, night_end = _night(cid, now)
    tonight = run == "night" and not in_night
    try:
        return db.create_backup_request(
            cluster_id=cid,
            vmid=vmid,
            run="night" if tonight else "now",
            comment=comment,
            protect_days=days,
            requested_by=actor,
            requested_at=now,
            not_before=night_start if tonight else now,
            expires_at=night_end if tonight else now + NOW_EXPIRES,
        )
    except db.BackupRequestOpen:
        raise Refused("open_request") from None


def _own(cluster: Mapping[str, Any], vmid: int, request_id: int) -> dict[str, Any] | None:
    request = db.get_backup_request(request_id)
    if request is None or request["cluster_id"] != cluster["id"] or request["vmid"] != vmid:
        return None
    return request


def withdraw(cluster: Mapping[str, Any], vmid: int, request_id: int, now: datetime) -> bool:
    """Take an open request back. False: not the guest's, not open, or its backup runs (never aborted here)."""
    request = _own(cluster, vmid, request_id)
    if request is None or request["outcome"] is not None:
        return False
    if request["task_id"]:
        task = db.own_tasks_by_id([request["task_id"]]).get(request["task_id"])
        if task is not None and task["ended_at"] is None:
            return False
    return db.end_backup_request(request_id, outcome="withdrawn", at=now)


def release(cluster: Mapping[str, Any], vmid: int, request_id: int, now: datetime) -> bool:
    """End a protection early: remembered here, the unprotect is planned. False: nothing to end."""
    return _own(cluster, vmid, request_id) is not None and db.ask_request_release(request_id, now)


def _line(request: Mapping[str, Any], *, now: datetime, running: bool, hold: str, local_only: bool) -> dict[str, Any]:
    """One line of the guest's box (`state` and the facts the template words)."""
    line: dict[str, Any] = {
        "id": request["id"],
        "comment": request["comment"],
        "by": request["requested_by"],
        "at": request["requested_at"],
        "can_withdraw": False,
        "can_release": False,
    }
    outcome = request["outcome"]
    if outcome is None:
        line["state"] = "running" if running else "waiting"
        line["hold"] = hold
        line["not_before"] = request["not_before"] if request["run"] == "night" else None
        line["can_withdraw"] = not running
        return line
    line["state"] = {"ok": "done"}.get(outcome, outcome)
    line["at"] = request["snapshot_time"] or request["ended_at"] or request["requested_at"]
    line["detail"] = request["detail"]
    if outcome != "ok":
        return line
    days = int(request["protect_days"] or 0)
    if not days:
        line["protection"] = "none"
    elif request["released_at"] is not None:
        line["protection"] = f"over_{request['release']}"
    elif request["snapshot_time"] is None:
        late = now - (request["ended_at"] or now) >= REQUEST_SNAPSHOT_WAIT
        line["protection"] = "unidentified" if late else "pending"
    elif request["release_asked_at"] is not None:
        line["protection"] = "ending"
    elif request["protected_at"] is None:
        line["protection"] = "pending"
    else:
        line["protection"] = "protected"
        line["can_release"] = True
    line["until"] = request["protect_until"]
    line["local_only"] = local_only
    return line


def box(cluster: Mapping[str, Any], vm: Mapping[str, Any], admin: bool, now: datetime) -> dict[str, Any] | None:
    """What the guest's box "Backup" shows: whether a request can be made (and why not), whether "tonight" is
    offered, and its requests (the open one, those of SHOWN_DAYS, every one still protected). None when the
    cluster's backups are not Backup Sentinel's and there is nothing to list."""
    cid, vmid = int(cluster["id"]), int(vm["vmid"])
    active = db.get_conductor_cluster(cid).get("mode") == "active"
    rows = [
        r
        for r in db.list_backup_requests(cid, vmid, since=now - timedelta(days=SHOWN_DAYS))
        if r["outcome"] != "withdrawn"
    ]
    if not active and not rows:
        return None
    state = _state()
    guest = next((g for g in state.guests if g.cluster_id == cid and g.vmid == vmid), None) if state else None
    holds = _holds(state) if any(r["outcome"] is None for r in rows) else {}
    tasks = db.own_tasks_by_id([r["task_id"] for r in rows if r["outcome"] is None and r["task_id"]])
    refused = _refusals(cid, rows)
    lines = []
    for request in rows:
        task = tasks.get(request["task_id"]) if request["task_id"] else None
        running = task is not None and task["ended_at"] is None
        local_only = False
        if state is not None and guest is not None and guest.offsite is not None and request["snapshot_time"]:
            pulled = state.last_sync.get(guest.offsite)
            copies = {s.time for s in state.snaps.get(guest.offsite, ())}
            local_only = pulled is not None and pulled > request["snapshot_time"] and (
                request["snapshot_time"] not in copies
            )  # fmt: skip
        line = _line(request, now=now, running=running, hold=holds.get(request["id"], ""), local_only=local_only)
        # the plan would start it, but the start was refused at the cluster: the executor's own sentence
        line["refusal"] = refused.get(request["vmid"], "") if line["state"] == "waiting" and not line["hold"] else ""
        lines.append(line)
    in_night = _night(cid, now)[0] if active else True
    return {
        "admin": admin,
        "vm_id": vm["id"],
        "vmid": vmid,
        "name": vm.get("name") or "",
        "group": guest.group if guest is not None else f"vm/{vmid}",
        "lines": lines,
        # with a protection asked the target datastore must be active too: the form says so when it is not
        "refused": refusal(cluster, vmid, writes=False, state=state) if active else "cluster_off",
        "datastore_off": active and refusal(cluster, vmid, writes=True, state=state) == "datastore_off",
        "ask_run": not in_night,
        "days_default": PROTECT_DAYS_DEFAULT,
        "days_max": PROTECT_DAYS_MAX,
        "comment_max": COMMENT_MAX,
    }


def open_marks(cluster_id: int) -> dict[int, str]:
    """vmid -> "waiting" | "running" for every guest of the cluster with an open request (the guest list's
    symbol)."""
    rows = db.open_backup_requests(cluster_id)
    tasks = db.own_tasks_by_id([r["task_id"] for r in rows if r["task_id"]]) if rows else {}
    out = {}
    for r in rows:
        task = tasks.get(r["task_id"]) if r["task_id"] else None
        out[r["vmid"]] = "running" if task is not None and task["ended_at"] is None else "waiting"
    return out
