"""The conductor's 60-second cycle: one observation, two plans that never mix.

`tick(now, act)`:
1. observe once (`observer.observe_full`);
2. plan on the state as observed — no virtual task, snapshot or
   verification of the dry run in it, every cluster not `active` off
   (`real_state`) — and hand the actions for datastores whose switch is
   `active` to `act` (the executor; none in stage 2 yet);
3. then the dry run (`dryrun.record`): the same observation with the dry
   run's virtual tasks on top, planned again, recorded for what is in dry run.

A virtual task can therefore neither block nor abort a real one, and a real
action never comes from a plan that saw virtual tasks. The two halves are
isolated: a failure in one does not keep the other from running (the first
failure is raised afterwards, for the loop to log; a second one is logged here).

One tick runs at a time: an in-process lock and a Postgres advisory lock
(`CONDUCTOR_LOCK_ID`) held for the whole tick, so a second worker or process
skips its tick instead of planning on the same state.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime, timedelta

from app import db
from app.services.conductor import dryrun, guest_names, maintenance, observer
from app.services.conductor.model import Action, GroupKey, State
from app.services.conductor.planner import plan, pull_holds, pull_waits, verify_holds, verify_waits

logger = logging.getLogger(__name__)

# pg advisory lock key of the conductor's tick ("BSCO").
CONDUCTOR_LOCK_ID = 0x4253434F
# Own tasks (conductor_tasks) are kept this long, then trimmed by the tick; protect/unprotect never (they are
# the provenance of Backup Sentinel's protections). Longer than anything reads back (observer/executor: 35 days).
OWN_TASK_KEEP_DAYS = 90
# Kinds the executor may get in stage 2, gated by the datastore's switch (protect / unprotect: the
# OFFSITE datastore's, the one the action names). Backups and syncs (dryrun._CLUSTER_KINDS) never reach
# it, whatever the cluster's mode.
_DATASTORE_KINDS = ("start_verify", "start_gc", "prune", "protect", "unprotect")

Act = Callable[[list[Action], observer.Observation, datetime], None]

_lock = threading.Lock()  # one tick at a time in this process
_last_lock = threading.Lock()
_last: tuple[observer.Observation, list[Action]] | None = None
_last_state: State | None = None  # of the latest finished observation: kept while the next one runs
# The last tick's groups whose verify waits for a write about to come (`planner.verify_waits`) -> why: on an
# active datastore from the real plan's state, on one in dry run from the dry run's. For the Run tab's notes.
_waits: dict[GroupKey, str] = {}
# The last tick's active routes with offsite copies missing and why they are not pulled (`planner.pull_holds`).
_pull_holds: list[dict] = []
# The last tick's GCs and verifies held for an interrupted pull (`planner.pull_waits`, from the real plan's state:
# only an own pull is ever interrupted). For the Run tab's notes.
_pull_waits: list[dict] = []
# The last tick's groups with an open snapshot -> what stands between them and their next verify
# (`planner.verify_holds`): an aborted or failed verify says in the Run tab when and why its next try comes.
_verify_holds: dict[GroupKey, tuple] = {}
_lock_busy_logged = False
_lock_lost_logged = False


def reset() -> None:
    """Forget the last tick (tests)."""
    global _lock_busy_logged, _lock_lost_logged, _last_state
    with _last_lock:
        _last_state = None
    _set_last(None)
    _set_waits({})
    _set_verify_holds({})
    _set_pull_holds([])
    _set_pull_waits([])
    _lock_busy_logged = _lock_lost_logged = False


def _set_waits(value: dict[GroupKey, str]) -> None:
    global _waits
    with _last_lock:
        _waits = value


def _set_verify_holds(value: dict[GroupKey, tuple]) -> None:
    global _verify_holds
    with _last_lock:
        _verify_holds = value


def last_verify_holds() -> dict[GroupKey, tuple]:
    """What stood between each group with an open snapshot and its next verify in the last tick."""
    with _last_lock:
        return dict(_verify_holds)


def _set_pull_holds(value: list[dict]) -> None:
    global _pull_holds
    with _last_lock:
        _pull_holds = value


def _set_pull_waits(value: list[dict]) -> None:
    global _pull_waits
    with _last_lock:
        _pull_waits = value


def last_pull_waits() -> list[dict]:
    """The GCs and verifies held for an interrupted pull in the last tick (see `_pull_waits`)."""
    with _last_lock:
        return list(_pull_waits)


def last_pull_holds() -> list[dict]:
    """The active routes with offsite copies missing in the last tick and why (see `_pull_holds`)."""
    with _last_lock:
        return list(_pull_holds)


def _set_last(value: tuple[observer.Observation, list[Action]] | None) -> None:
    global _last, _last_state
    with _last_lock:
        _last = value
        if value is not None:
            _last_state = value[0].state


def last_state() -> State | None:
    """The state the latest finished observation saw. Unlike `last` it stays while the next tick observes
    (which takes a while and clears `last`): what a running task is guessed to need is read from it, and a
    page drawn during a tick must not fall back to an older guess. None before the first tick."""
    with _last_lock:
        return _last_state


def last_verify_waits() -> dict[GroupKey, str]:
    """The groups whose verify waited for a write of them in the last tick (see `_waits`)."""
    with _last_lock:
        return dict(_waits)


def last() -> tuple[observer.Observation, list[Action]] | None:
    """The last tick's observation and real plan (None before the first tick)."""
    with _last_lock:
        return _last


def real_state(state: State) -> State:
    """The state the real plan runs on: as observed, with every cluster whose
    switch is not `active` off. A dry-run cluster's due guest then takes no
    slot in the real plan; backups and syncs started by the existing PVE/PBS
    jobs still occupy theirs as observed running tasks."""
    return replace(
        state,
        clusters=tuple(c if c.mode == "active" else replace(c, mode="off") for c in state.clusters),
        # --- stage 4: offsite --- a route whose own switch is not `active` pulls nothing real
        routes=tuple(r if r.mode == "active" else replace(r, mode="off") for r in state.routes),
        # --- end stage 4 ---
    )


def active_actions(actions: Iterable[Action], state: State) -> list[Action]:
    """The actions of a real plan that the executor may carry out: verify, GC,
    prune and protect/unprotect on a datastore in mode `active`, and an abort of an own verify
    (a real UPID observed in `state`) on such a datastore; (stage 3) the backup of a guest of a
    cluster in mode `active`; (stage 4) a pull of a route in mode `active` and an abort of an own pull."""
    active = {d.key for d in state.datastores if d.mode == "active"}
    active_clusters = {c.id for c in state.clusters if c.mode == "active"}  # stage 3
    active_routes = {r.id for r in state.routes if r.mode == "active"}  # stage 4
    real_tasks = {t.upid: t for t in state.tasks if t.upid and not t.upid.startswith(dryrun.VIRTUAL_PREFIX)}
    chosen: list[Action] = []
    for action in actions:
        if action.kind in _DATASTORE_KINDS:
            if action.ds in active:
                chosen.append(action)
        # --- stage 4: offsite --- a pull of a route switched to active
        elif action.kind == "start_sync":
            if action.route_id is not None and action.route_id in active_routes:
                chosen.append(action)
        # --- end stage 4 ---
        elif action.kind == "abort":
            task = real_tasks.get(action.upid)
            # An own verify or (stage 4) an own pull: GC is never aborted, a foreign task never.
            if task is not None and task.ours and task.kind == "verify" and task.ds in active:
                chosen.append(action)
            # --- stage 4: offsite --- an own pull (any route: window end ends what Backup Sentinel started)
            elif task is not None and task.ours and task.kind == "sync":
                chosen.append(action)
            # --- end stage 4 ---
        # --- stage 3: a backup of a guest of a cluster in mode `active` (backup_exec starts it) ---
        elif action.kind == "start_backup" and action.cluster_id in active_clusters:
            chosen.append(action)
        # --- end stage 3 ---
    return chosen


def tick(now: datetime, act: Act | None = None) -> None:
    """One cycle (see the module docstring). Nothing happens — no
    observation, no API call — while no switch is in dry run or active.
    `act` is called whenever given, with the (possibly empty) actions, unless
    the connection holding the lock was lost. `last()` is None after a tick
    whose observation or real plan failed."""
    global _lock_busy_logged, _lock_lost_logged
    with _lock:
        dry_run = db.conductor_dry_run_active() or db.conductor_routes_dry_run()  # stage 4: a route alone too
        if not (dry_run or db.conductor_active() or db.conductor_routes_active()):  # stage 4: routes
            return
        with db.advisory_lock(CONDUCTOR_LOCK_ID) as lock:
            if not lock.acquired:
                if not _lock_busy_logged:
                    logger.info("Conductor tick skipped: another tick holds the lock")
                    _lock_busy_logged = True
                return
            _lock_busy_logged = False
            _set_last(None)
            obs = observer.observe_full(now)
            failure: Exception | None = None
            waits: dict[GroupKey, str] = {}
            try:
                state = real_state(obs.state)
                real = plan(state)  # nothing virtual in it, no backup or sync of a cluster not active
                _set_last((obs, real))
                guest_names.remember(obs.state)  # the names are then known right after the next app start
                active = {d.key for d in state.datastores if d.mode == "active"}
                waits.update((k, why) for k, why in verify_waits(state).items() if k[:2] in active)
                _set_pull_holds(pull_holds(state))
                try:  # a display's text: it never costs the tick
                    _set_verify_holds({k: v for k, v in verify_holds(state).items() if k[:2] in active})
                except Exception:
                    logger.exception("Conductor: verify holds not worked out")
                    _set_verify_holds({})
                _set_pull_waits(pull_waits(state))
                if act is not None:
                    if lock.alive():
                        _lock_lost_logged = False
                        act(active_actions(real, state), obs, now)
                    elif not _lock_lost_logged:
                        logger.warning("Conductor: the connection holding the tick lock is gone; nothing carried out")
                        _lock_lost_logged = True
            except Exception as exc:  # the dry run still records this tick
                failure = exc
            if dry_run:
                try:
                    waits.update(dryrun.record(obs, now) or {})
                except Exception as exc:
                    if failure is None:
                        failure = exc
                    else:
                        logger.exception("Conductor dry run failed as well")
            _set_waits(waits)
            try:  # mark ended virtual tasks, delete rows older than KEEP_DAYS: dry run and active alike
                db.finish_conductor_decisions(now, now - timedelta(days=dryrun.KEEP_DAYS))
                db.trim_own_tasks(now - timedelta(days=OWN_TASK_KEEP_DAYS))  # protect/unprotect are kept
                db.trim_maintenance(now - timedelta(days=maintenance.KEEP_PAST_DAYS))  # over one-time windows
            except Exception as exc:
                if failure is None:
                    failure = exc
                else:
                    logger.exception("Conductor: trimming the decisions failed as well")
            if failure is not None:
                raise failure
