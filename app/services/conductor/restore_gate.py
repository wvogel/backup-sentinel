"""The conductor's word on a queued restore test (stage 5): may it start now?

The restore queue (`restore_orchestrator.drain`) keeps doing the restore; it asks `check` as its LAST
check before `execute`. The gate can only say "wait", never "start": a run is HELD iff

- its trigger is `scheduled` (a manual run is never held; its verdict is recorded as "started anyway"),
- its source datastore — `plan.source` resolved to `(pbs_host, store)` through
  `backup_location.match_pbs_connection` (names, aliases, DNS) + `job_view.pbs_host` — is in mode
  `active`, read fresh from the database at that moment, and
- the planner's verdict (`planner.restore_verdict` on the last tick's state) is "wait".

Mode `dry_run` only records what the gate would have done. Mode `off`, an unresolved source, or no
datastore in dry run or active at all (checked first; nothing else runs then): the queue behaves exactly
as before. Fail closed only where gated: for an active source datastore, a missing or stale tick (older
than GATE_MAX_AGE), a tick that does not know the datastore yet, or any error after the mode is known
holds the run. Before the mode is known, an error does not hold it (today's behaviour), logged once.

The gate answers from the last tick in memory: no PVE/PBS/restore-host call. It writes no task: its only
write is one `conductor_decisions` row per run and reason (renewed after RENEW), for the timeline and the
reports. It also tells the observer which restore runs are waiting (`waiting_wants`, the planner's
`State.restore_queue`) and which running ones still read their PBS (`running_tasks`).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db, db_conductor_restore, db_restore
from app.services import backup_location, job_view
from app.services.conductor import planner
from app.services.conductor.model import GroupKey, RestoreWant, Task

logger = logging.getLogger(__name__)

# The conductor loop ticks every TICK_SECONDS (web.sync.CONDUCTOR_TICK_SECONDS) after a tick's observation:
# two ticks apart plus one more for a slow observation is still fresh; beyond it the view is unknown.
TICK_SECONDS = 60
GATE_MAX_AGE = timedelta(seconds=3 * TICK_SECONDS)
# Phases of a running run that read the PBS (setup before the first named phase is None/"setup"; a disk
# at 100 % is "finalizing" while the next disk of a multi-disk guest is still to be read).
READING_PHASES = (None, "setup", "preflight", "helper", "restoring", "finalizing")
UPID_PREFIX = "restore-run:"
KIND = "restore_test"
KIND_MANUAL = "restore_test_manual"
RENEW = timedelta(hours=24)  # a reason lasting this long gets its row again
NOTIFY_AFTER = timedelta(hours=24)  # a test held this long is notified (once per run)
# A want the gate was not asked about for this long (a few cycles of the 45 s queue watchdog) no longer
# reserves its datastore in the planner (the queue skips it before the gate, e.g. it does not fit the disk
# now): it must not starve a GC.
WANT_MAX_AGE = timedelta(minutes=5)
WAIT_UNKNOWN = "restore_wait_conductor_unknown"
WAIT_ERROR = "restore_wait_gate_error"
GATE_WAITS = (WAIT_UNKNOWN, WAIT_ERROR)
_GATED_MODES = ("dry_run", "active")
_DNS_TTL_S = 600.0


@dataclass(frozen=True)
class GateAnswer:
    hold: bool
    reason: str
    mode: str
    group: GroupKey | None
    # What the run waits for, when it is a task: (kind, namespace, group, started, upid); started None for a
    # task the last plan has only just started.
    holder: tuple[str, str, str, datetime | None, str] | None = None


_NOT_GATED = GateAnswer(hold=False, reason="", mode="off", group=None)

_lock = threading.Lock()
_wants: dict[int, RestoreWant] = {}  # run id -> its want (runs the gate was asked about)
_asked: dict[int, datetime] = {}  # run id -> when the gate was asked about it last
_answers: dict[int, GateAnswer] = {}  # run id -> the last answer
_planned: dict[int, datetime] = {}  # run id -> when it was last asked with its plan (the full question)
_held_logged: dict[int, str] = {}  # run id -> the held reason logged last
_held_since: dict[int, datetime] = {}  # run id -> when its current hold began (in memory: a restart starts again)
_unresolved_logged: set[str] = set()
_errors_logged: set[str] = set()
_dns_cache: dict[str, tuple[float, set[str]]] = {}
# The last tick the gate saw: engine.last() is None while a tick observes (it is cleared first), which must
# not turn every answer into "unknown" for the length of an observation.
_last_tick: Any = None


def reset() -> None:
    """Forget everything in memory (tests)."""
    global _last_tick, _notes_saved, _remembered
    _notes_saved = "{}"  # nothing kept, nothing to write
    _remembered = {}
    with _lock:
        _last_tick = None
        _wants.clear()
        _asked.clear()
        _answers.clear()
        _planned.clear()
        _held_logged.clear()
        _held_since.clear()
        _unresolved_logged.clear()
        _errors_logged.clear()
        _dns_cache.clear()


def _dns(host: str) -> set[str]:
    return backup_location._dns(host)


def _resolve(host: str) -> set[str]:
    """DNS answers cached for a while: the drain asks often, a lookup must not slow it down."""
    now = time.monotonic()
    with _lock:
        cached = _dns_cache.get(host)
    if cached is not None and now - cached[0] < _DNS_TTL_S:
        return cached[1]
    answer = _dns(host)
    with _lock:
        _dns_cache[host] = (now, answer)
    return answer


def _log_once(bucket: set[str], key: str, message: str, *args: Any, exc: bool = False) -> None:
    with _lock:
        if key in bucket:
            return
        bucket.add(key)
    (logger.exception if exc else logger.warning)(message, *args)


def source_key(
    source: Mapping[str, Any], vmid: int, guest_type: str, conns: Iterable[Mapping[str, Any]]
) -> GroupKey | None:
    """The source group `(pbs_host, store, ns, "vm/<vmid>" | "ct/<vmid>")` a restore reads, with the
    host of the registered PBS connection it names; None when it names none (logged once per host)."""
    host = str(source.get("pbs") or "").strip().lower()
    store = str(source.get("datastore") or "")
    if not host or not store:
        return None
    conn = backup_location.match_pbs_connection(host, conns, _resolve)
    if conn is None:
        _log_once(
            _unresolved_logged,
            host,
            "Conductor: restore source PBS %s is not registered; its restore tests are not gated"
            " (add the restore host's name as an alias of the PBS connection)",
            host,
        )
        return None
    kind = "ct" if guest_type == "lxc" else "vm"
    return (
        job_view.pbs_host(str(conn.get("api_url") or "")),
        store,
        str(source.get("namespace") or ""),
        f"{kind}/{vmid}",
    )


def _fresh_mode(key: tuple[str, str]) -> str:
    for row in db.list_conductor_datastores():
        if (row["pbs_host"], row["store"]) == key:
            return str(row["mode"])
    return "off"


def _queued_row(run_id: int) -> Mapping[str, Any] | None:
    for row in db_conductor_restore.queued_restore_runs():
        if row["id"] == run_id:
            return row
    return None


# Reasons that hold every scheduled test reading one datastore alike, whatever the guest: once one test of a
# queue pass got such an answer, the others on that datastore take it over without being judged again.
_STORE_WIDE = frozenset(
    {
        "restore_wait_unknown_datastore",
        "restore_wait_global_stop",
        "restore_wait_global_pause",
        "restore_wait_pbs_maintenance",
        "restore_wait_gc",
        "restore_wait_gc_due",
        "restore_wait_busy_slow",
        "restore_wait_verify_due",
    }
)


def _shared(memo: dict | None, want: RestoreWant, mode: str, now: datetime) -> tuple[str, Holder | None] | None:
    """The answer another test of this pass got for the same datastore, when it holds this one too."""
    if memo is None or mode != "active" or not want.scheduled:
        return None
    known = memo.get((want.group[0], want.group[1]))
    if known is None:
        return None
    if known[0] == "restore_wait_busy_slow" and now - want.queued_at >= planner.RESTORE_SLOW_MAX_WAIT:
        return None  # waited long: it may start beside backups and pulls, so it is judged on its own
    return known


def check(run: Mapping[str, Any], plan: Any, *, now: datetime | None = None, memo: dict | None = None) -> GateAnswer:
    """The gate's answer for a queued run about to start (see the module docstring). Never raises.
    `memo` is one queue pass's memory (datastore -> answer that holds all its scheduled tests): many guests
    hang on few datastores, so a busy one is judged once per pass."""
    now = now or datetime.now(UTC)
    run_id = int(run["id"])
    try:
        if not (db.conductor_active() or db.conductor_dry_run_active()):
            _forget(run_id)
            return _NOT_GATED
        queued = _queued_row(run_id) or {}
        source = dict(getattr(plan, "source", None) or {})
        vmid = int(source.get("src_vmid") or queued.get("vmid") or 0)
        guest_type = str(getattr(plan, "guest_type", None) or queued.get("guest_type") or "qemu")
        group = source_key(source, vmid, guest_type, db.list_pbs_connections())
        if group is None:
            _forget(run_id)
            return _NOT_GATED
        mode = _fresh_mode((group[0], group[1]))
    except Exception:
        _log_once(_errors_logged, "before_mode", "Conductor: restore gate failed before the mode was known; not held")
        return _NOT_GATED
    if mode not in _GATED_MODES:
        _forget(run_id)
        return GateAnswer(hold=False, reason="", mode=mode, group=group)
    scheduled = str(run.get("trigger") or queued.get("trigger") or "scheduled") == "scheduled"
    want = RestoreWant(
        run_id=run_id,
        group=group,
        cluster_id=queued.get("cluster_id"),
        queued_at=run.get("queued_at") or queued.get("queued_at") or now,
        scheduled=scheduled,
    )
    holder = None
    try:
        reason, holder = _shared(memo, want, mode, now) or _reason(want, mode, now)
        if memo is not None and mode == "active" and scheduled and reason in _STORE_WIDE:
            memo.setdefault((group[0], group[1]), (reason, holder))
    except Exception:
        _log_once(
            _errors_logged, "after_mode", "Conductor: restore gate failed; restore tests from active datastores wait"
        )
        reason = WAIT_ERROR
    waits = reason not in (planner.RESTORE_START, planner.RESTORE_NOT_CONDUCTED)
    answer = GateAnswer(
        hold=waits and mode == "active" and scheduled, reason=reason, mode=mode, group=group, holder=holder
    )
    try:
        record(run_id, want, reason, mode, now)
    except Exception:
        _log_once(_errors_logged, "record", "Conductor: recording a restore gate decision failed")
    with _lock:
        _wants[run_id] = want
        _asked[run_id] = now
        _answers[run_id] = answer
        _planned[run_id] = now
        logged = _held_logged.get(run_id)
        if answer.hold:
            _held_logged[run_id] = reason
            since = _held_since.setdefault(run_id, now)
        else:
            _held_logged.pop(run_id, None)
            _held_since.pop(run_id, None)
    if answer.hold and logged != reason:
        logger.info("restore run %s held by the conductor: %s", run_id, reason)
    if answer.hold and now - since >= NOTIFY_AFTER:
        _notify_held(run_id, group, reason)
    return answer


# How long a held run is asked without its plan: after that the queue builds the plan again (its source may
# have changed, and the full question also records and notifies).
REPLAN_AFTER = timedelta(minutes=30)


def held_without_plan(run_id: int, *, now: datetime | None = None) -> bool:
    """True when a run the gate held at its last full question is still held, judged from what that question
    learned (its source datastore) and the last tick: the queue then skips it without building its plan.
    Building a plan asks the restore host for the guest's backups; with dozens of runs waiting for one busy
    datastore that took minutes on every pass, before the one run that can start was reached. False for
    anything else (never asked, not held, asked long ago, any error): the queue asks in full. Never raises."""
    now = now or datetime.now(UTC)
    with _lock:
        want, answer, planned = _wants.get(run_id), _answers.get(run_id), _planned.get(run_id)
    if want is None or answer is None or not answer.hold or planned is None or now - planned > REPLAN_AFTER:
        return False
    try:
        if not db.conductor_active():
            return False
        mode = _fresh_mode((want.group[0], want.group[1]))
        if mode != "active":
            return False
        reason, holder = _reason(want, mode, now)
    except Exception:
        return False
    if reason in (planner.RESTORE_START, planner.RESTORE_NOT_CONDUCTED):
        return False
    with _lock:
        if run_id in _answers:  # not forgotten meanwhile
            _asked[run_id] = now
            _answers[run_id] = GateAnswer(hold=True, reason=reason, mode=mode, group=want.group, holder=holder)
    return True


def _notify_held(run_id: int, group: GroupKey, reason: str) -> None:
    """One notification per run held for NOTIFY_AFTER (notify_conductor keeps it to one per run)."""
    try:
        from app.i18n import ts
        from app.services import notifications
        from app.services.conductor import restore_timeline

        subject = "/".join(p for p in group if p)
        words = restore_timeline.reason_words(reason, group[1], restore_timeline.pbs_name(group[0]), tr=ts)
        from app.services.conductor import guest_names

        notifications.notify_conductor("restore_held", subject, str(run_id), reason=words,
                                       guest=lambda: guest_names.by_place()(group) or "")  # fmt: skip
    except Exception:
        _log_once(_errors_logged, "notify", "Conductor: notifying a held restore test failed")


_HOLDER_KINDS = {"restore_wait_gc": ("gc",), "restore_wait_busy_slow": ("verify", "restore", "sync", "backup", "gc")}
Holder = tuple[str, str, str, datetime | None, str]


def _holder(tasks: Any, key: tuple[str, str], reason: str) -> Holder | None:
    """The running task a waiting run waits for: of the kinds that make this reason, the one that holds
    longest (a verify before a pull before a backup), and of those the one started first."""
    for kind in _HOLDER_KINDS.get(reason, ()):
        mine = [t for t in tasks if t.kind == kind and (t.ds == key or t.src == key)]
        if mine:
            task = min(mine, key=lambda t: t.started)
            return (task.kind, task.ns, task.group, task.started, task.upid)
    return None


def _reason(want: RestoreWant, mode: str, now: datetime) -> tuple[str, Holder | None]:
    """The planner's reason on the last tick's state, with the source datastore's fresh mode; and the task
    the run waits for, when the reason is one."""
    from app.services.conductor import engine  # engine imports observer, observer imports this module

    last = _tick(engine.last())
    if last is None or now - last[0].state.now > GATE_MAX_AGE:
        return WAIT_UNKNOWN, None
    obs, actions = last
    # Judged alone: the queue starts one run at a time, so another queued want (skipped before the gate, e.g.
    # by the disk check) must not take the slot; and the drain only asks when no restore run is active, so a
    # restore run the tick still saw reading has ended: neither its own task nor the read task the PBS showed
    # for it keeps the next test from the same slow datastore waiting.
    observed = engine.real_state(obs.state)
    ended = _ended_reads(observed.now)
    state = replace(
        observed,
        restore_queue=(),
        tasks=tuple(
            t
            for t in observed.tasks
            if not t.upid.startswith(UPID_PREFIX) and not (t.kind == "restore" and (t.ds, t.ns, t.group) in ended)
        ),
    )
    key = (want.group[0], want.group[1])
    store = next((d for d in state.datastores if d.key == key), None)
    if store is None:  # the tick has not seen this datastore yet (just switched on)
        return WAIT_UNKNOWN, None
    if store.mode != mode:
        state = replace(state, datastores=tuple(replace(d, mode=mode) if d.key == key else d for d in state.datastores))
        store = replace(store, mode=mode)
    verdict = planner.restore_verdict(state, want)
    if not verdict.start:
        return verdict.reason, _holder(state.tasks, key, verdict.reason)
    # What the last real plan started (the executor may have started it a moment ago; the next tick's
    # observation shows it running): a GC there, or on a slow datastore anything heavy reading or writing it.
    for a in actions:
        if a.kind == "start_gc" and a.ds == key:
            return "restore_wait_gc", ("gc", "", "", None, "")
    if store.slow:
        for a in actions:
            if a.kind.startswith("start_") and (a.ds == key or a.src == key):
                just = (a.kind.removeprefix("start_"), str(getattr(a, "ns", "") or ""), str(a.group or ""), None, "")
                return "restore_wait_busy_slow", just
    return verdict.reason, None


def _ended_reads(at: datetime) -> set[tuple[tuple[str, str], str, str]]:
    """(datastore, namespace, group) of the restore runs that read at `at` and have ended since."""
    out: set[tuple[tuple[str, str], str, str]] = set()
    try:
        runs = db_conductor_restore.ended_restore_sources(at)
        conns = db.list_pbs_connections() if runs else []
    except Exception:
        return out
    for run in runs:
        source = {
            "pbs": run.get("source_pbs"),
            "datastore": run.get("source_datastore"),
            "namespace": run.get("source_namespace"),
        }
        group = source_key(source, int(run["vmid"]), str(run.get("guest_type") or "qemu"), conns)
        if group is not None:
            out.add(((group[0], group[1]), group[2], group[3]))
    return out


def _tick(last: Any) -> Any:
    """The last tick, or the one seen before while a tick is in progress (engine.last() is None then)."""
    global _last_tick
    with _lock:
        if last is not None:
            _last_tick = last
        return _last_tick


def _forget(run_id: int) -> None:
    with _lock:
        _drop(run_id)


def _drop(run_id: int) -> None:  # under _lock
    _held_since.pop(run_id, None)
    _wants.pop(run_id, None)
    _asked.pop(run_id, None)
    _answers.pop(run_id, None)
    _planned.pop(run_id, None)
    _held_logged.pop(run_id, None)


def record(run_id: int, want: RestoreWant, verdict_reason: str, mode: str, now: datetime) -> None:
    """One conductor_decisions row when the reason (or the mode) changed since the run's latest row, or
    that row is older than RENEW."""
    latest = db_conductor_restore.latest_gate_row(run_id)
    if (
        latest is not None
        and latest["reason"] == verdict_reason
        and latest["mode"] == mode
        and now - latest["decided_at"] < RENEW
    ):
        return
    host, store, ns, grp = want.group
    db.insert_conductor_decisions(
        [
            {
                "decided_at": now,
                "cluster_id": want.cluster_id,
                "pbs_host": host,
                "store": store,
                "ns": ns,
                "grp": grp,
                "node": "",
                "kind": KIND if want.scheduled else KIND_MANUAL,
                "reason": verdict_reason,
                "virtual_start": now,
                "virtual_end": now,
                "mode": mode,
                "upid": f"{UPID_PREFIX}{run_id}",
                "route_id": None,
                "aborted_at": None,
                "ended": True,
                "src_host": "",
                "src_store": "",
                "task_id": None,
                "snapshot_time": None,
                "src_ns": "",
            }
        ]
    )


def waiting_wants(now: datetime | None = None) -> tuple[RestoreWant, ...]:
    """The remembered wants of runs still queued, in queue order (one query). Empty after a restart
    until the next drain pass asks the gate (the last-plan check in `check` covers that gap), and while the
    queue is paused (nothing starts then); a want not asked about for WANT_MAX_AGE is left out."""
    from app.services import restore_config

    now = now or datetime.now(UTC)
    with _lock:
        if not _wants:
            return ()
    order = [row["id"] for row in db_conductor_restore.queued_restore_runs()]
    queued = set(order)
    with _lock:
        for run_id in [r for r in _wants if r not in queued]:
            _drop(run_id)
        fresh = [r for r in order if r in _wants and now - _asked.get(r, now) <= WANT_MAX_AGE]
        wants = tuple(_wants[r] for r in fresh)
    if wants and (restore_config.queue_paused() or db_restore.has_active_run()):
        return ()  # nothing starts while paused or while the single slot is taken
    return wants


def without_pull_readers(observed: Iterable[Task], own_rows: Iterable[Mapping[str, Any]]) -> list[Task]:
    """The observed tasks without the PBS `reader` tasks (kind `restore`) that are the source side of a pull
    (live fact F3: a pull reads its source PBS through a `reader` task of the remote's user). Such a reader is
    dropped when an own pull still open names that source datastore, namespace and group, or when a running
    sync reads out of that datastore (of the same group, or of a group not known: a sync job run per
    namespace). The pull itself still occupies the source (`planner._Occupancy` counts a sync on its `src`).
    A restore test's own `restore-run:` task is never dropped."""
    tasks = list(observed)
    pulls = {
        (str(r.get("src_host") or ""), str(r.get("src_store") or ""), str(r.get("src_ns") or ""), str(r["grp"] or ""))
        for r in own_rows
        if r["kind"] == "sync" and r["ended_at"] is None and r.get("src_host")
    }
    reading = [(t.src, t.group) for t in tasks if t.kind == "sync" and t.src is not None]

    def pull_reader(t: Task) -> bool:
        if t.kind != "restore" or t.upid.startswith(UPID_PREFIX):
            return False
        if (t.ds[0], t.ds[1], t.ns, t.group) in pulls:
            return True
        return any(src == t.ds and (not group or group == t.group) for src, group in reading)

    return [t for t in tasks if not pull_reader(t)]


def running_tasks(observed: Iterable[Task], conns: list[Mapping[str, Any]]) -> list[Task]:
    """A `restore` task per running run that still reads its PBS (READING_PHASES) and whose source
    resolves — unless the PBS already shows a restore of the same datastore, namespace and group."""
    seen = {(t.ds, t.ns, t.group) for t in observed if t.kind == "restore"}
    out: list[Task] = []
    for run in db_conductor_restore.running_restore_sources():
        if run.get("phase") not in READING_PHASES:
            continue
        source = {
            "pbs": run.get("source_pbs"),
            "datastore": run.get("source_datastore"),
            "namespace": run.get("source_namespace"),
        }
        group = source_key(source, int(run["vmid"]), str(run.get("guest_type") or "qemu"), conns)
        if group is None:
            continue
        ds = (group[0], group[1])
        if (ds, group[2], group[3]) in seen:
            continue
        out.append(
            Task(
                kind="restore",
                ds=ds,
                ns=group[2],
                group=group[3],
                node="",
                src=None,
                started=run.get("started_at") or datetime.now(UTC),
                ours=False,
                cluster_id=run.get("cluster_id"),
                upid=f"{UPID_PREFIX}{run['id']}",
            )
        )
    return out


_NOTES_KEY = "conductor.restore_gate_notes"
# For this long after an app start a run the gate has no real answer for yet (not asked, or asked before the
# first observation) is shown with the reason kept from before the start.
REMEMBERED_FOR_S = 300.0
_notes_saved: str | None = None  # what `remember` wrote last, so an unchanged pass writes nothing
_remembered: dict[int, dict[str, Any]] | None = None  # the notes kept before this app start, read once
_born = time.monotonic()


def remember() -> None:
    """Keep the queued runs' reasons for the time right after the next app start, when the gate has not been
    asked yet and the page would show the waiting tests without one. Written only when they changed. Never
    raises."""
    global _notes_saved
    try:
        with _lock:
            ids = list(_answers)
        notes = {}
        for run_id in ids:
            note = _own_note(run_id)
            if note is None or note["reason"] in GATE_WAITS:
                continue
            holder = note.get("holder")
            if holder and holder.get("started") is not None:
                note = {**note, "holder": {**holder, "started": holder["started"].isoformat()}}
            notes[str(run_id)] = note
        text = json.dumps(notes, sort_keys=True, separators=(",", ":"))
        if text != _notes_saved:
            db.save_settings({_NOTES_KEY: text})
            _notes_saved = text
    except Exception:
        logger.debug("The waiting restore tests' reasons could not be kept", exc_info=True)


def _kept_note(run_id: int) -> dict[str, Any] | None:
    """The reason kept before this app start, while it may still be shown."""
    global _remembered
    if time.monotonic() - _born > REMEMBERED_FOR_S:
        return None
    if _remembered is None:
        kept: dict[int, dict[str, Any]] = {}
        try:
            for key, note in json.loads(db.get_settings_dict(_NOTES_KEY).get(_NOTES_KEY) or "{}").items():
                holder = note.get("holder")
                if holder and holder.get("started"):
                    holder["started"] = datetime.fromisoformat(holder["started"])
                kept[int(key)] = note
        except Exception:
            kept = {}
        _remembered = kept
    return _remembered.get(run_id)


def queue_note(run_id: int) -> dict[str, Any] | None:
    """The gate's last answer for a queued run while it waits: {"reason", "mode", "store", "pbs"} and, when it
    waits for a task, "holder" (kind, ns, group, started, upid); None otherwise (not gated, or allowed to
    start). Right after an app start, until the gate has a real answer for the run, the reason kept from
    before the start."""
    with _lock:
        answer = _answers.get(run_id)
    if answer is None or answer.reason in GATE_WAITS:
        kept = _kept_note(run_id)
        if kept is not None:
            # A kept reason is from before the start: one that names a task is shown only while a tick of
            # this app run still sees that task (none yet: not known, so not said).
            return None if _holder_gone(kept, unknown=True) else kept
    note = _own_note(run_id)
    if note is not None and _holder_gone(note):
        return None
    return note


def _holder_gone(note: Mapping[str, Any], unknown: bool = False) -> bool:
    """True when the task the note names has ended since: the last tick no longer saw it. The queue asks
    the gate only while no restore test runs, so during one the answer of a waiting test stands still, and
    it would go on naming a verify that is long over. `unknown`: the answer while there is no tick to tell."""
    holder = note.get("holder")
    if not holder:
        return False
    upid = holder.get("upid")
    try:
        from app.services.conductor import engine  # engine imports observer, observer imports this module

        # The engine's own last tick, not the one the gate saw when it was last asked: that one stands still
        # for as long as the answer does (seen live: a verify of two minutes named for a quarter of an hour).
        last = _tick(engine.last())
    except Exception:
        return unknown
    if last is None:
        return unknown
    try:
        tasks = last[0].state.tasks
        if upid:
            return all(t.upid != upid for t in tasks)
        # A task the plan had only just started when the gate answered has no id in the answer (seen live:
        # every waiting test named such a verify for as long as tests ran): told by what it is and works on.
        key = (note.get("pbs"), note.get("store"))
        what = (holder.get("kind"), holder.get("ns") or "", holder.get("group") or "")
        return not any((t.kind, t.ns, t.group) == what and key in (t.ds, t.src) for t in tasks)
    except Exception:
        return unknown


def _own_note(run_id: int) -> dict[str, Any] | None:
    with _lock:
        answer = _answers.get(run_id)
    if answer is None or answer.group is None or answer.mode not in _GATED_MODES:
        return None
    if answer.reason in (planner.RESTORE_START, planner.RESTORE_NOT_CONDUCTED, ""):
        return None
    if answer.reason == WAIT_UNKNOWN:
        # The gate does not know yet what the datastore is doing (no tick since the app start, or a stale
        # one): that is no reason to tell. The test is listed as waiting, and that is all there is to say.
        return None
    note: dict[str, Any] = {
        "reason": answer.reason,
        "mode": answer.mode,
        "store": answer.group[1],
        "pbs": answer.group[0],
    }
    if answer.holder is not None:
        kind, ns, group, started, upid = answer.holder
        note["holder"] = {"kind": kind, "ns": ns, "group": group, "started": started, "upid": upid}
    return note
