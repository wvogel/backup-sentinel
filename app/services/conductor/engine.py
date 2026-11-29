"""The conductor's 60-second cycle: one observation, two plans that never mix.

`tick(now, act)`:
1. observe once (`observer.observe_full`);
2. plan on the state exactly as observed — no virtual task, snapshot or
   verification of the dry run in it — and hand the actions for datastores
   whose switch is `active` to `act` (the executor; none in stage 2 yet);
3. then the dry run (`dryrun.record`): the same observation with the dry
   run's virtual tasks on top, planned again, recorded for what is in dry run.

A virtual task can therefore neither block nor abort a real one, and a real
action never comes from a plan that saw virtual tasks. The two halves are
isolated: a failure in one does not keep the other from running (the first
failure is raised afterwards, for the loop to log).

One tick runs at a time: an in-process lock and a Postgres advisory lock
(`CONDUCTOR_LOCK_ID`) held for the whole tick, so a second worker or process
skips its tick instead of planning on the same state.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from datetime import datetime

from app import db
from app.services.conductor import dryrun, observer
from app.services.conductor.model import Action, State
from app.services.conductor.planner import plan

logger = logging.getLogger(__name__)

# pg advisory lock key of the conductor's tick ("BSCO").
CONDUCTOR_LOCK_ID = 0x4253434F
# Kinds the executor may get in stage 2, gated by the datastore's switch.
# Backups and syncs (dryrun._CLUSTER_KINDS) never reach it, whatever the cluster's mode.
_DATASTORE_KINDS = ("start_verify", "start_gc", "prune")

# Abort reasons that only make room for a start of a cluster-gated kind
# (planner: a slow datastore's verify yields to a backup starting there).
# Such a start is never carried out in stage 2, so neither is the abort: it
# would end a verify for a backup that PVE's own job may run at another time.
_MAKES_ROOM = ("backup_due",)

Act = Callable[[list[Action], observer.Observation, datetime], None]

_lock = threading.Lock()  # one tick at a time in this process
_last_lock = threading.Lock()
_last: tuple[observer.Observation, list[Action]] | None = None
_lock_busy_logged = False


def reset() -> None:
    """Forget the last tick (tests)."""
    global _last, _lock_busy_logged
    with _last_lock:
        _last = None
    _lock_busy_logged = False


def last() -> tuple[observer.Observation, list[Action]] | None:
    """The last tick's observation and real plan (None before the first tick)."""
    with _last_lock:
        return _last


def active_actions(actions: Iterable[Action], state: State) -> list[Action]:
    """The actions of a real plan that the executor may carry out: verify, GC
    and prune on a datastore in mode `active`, and an abort of a real task
    (no `virtual:` UPID, observed in `state`) on such a datastore — unless it
    only makes room for a backup (`_MAKES_ROOM`). Backups and syncs never
    (stage 2)."""
    active = {d.key for d in state.datastores if d.mode == "active"}
    real_tasks = {t.upid: t for t in state.tasks if t.upid and not t.upid.startswith(dryrun.VIRTUAL_PREFIX)}
    chosen: list[Action] = []
    for action in actions:
        if action.kind in _DATASTORE_KINDS:
            if action.ds in active:
                chosen.append(action)
        elif action.kind == "abort" and action.reason not in _MAKES_ROOM:
            task = real_tasks.get(action.upid)
            if task is not None and task.ds in active:
                chosen.append(action)
    return chosen


def tick(now: datetime, act: Act | None = None) -> None:
    """One cycle (see the module docstring). Nothing happens — no
    observation, no API call — while no switch is in dry run or active.
    `act` is called whenever given, with the (possibly empty) actions."""
    global _last, _lock_busy_logged
    with _lock:
        dry_run = db.conductor_dry_run_active()
        if not (dry_run or db.conductor_active()):
            return
        with db.advisory_lock(CONDUCTOR_LOCK_ID) as acquired:
            if not acquired:
                if not _lock_busy_logged:
                    logger.info("Conductor tick skipped: another tick holds the lock")
                    _lock_busy_logged = True
                return
            _lock_busy_logged = False
            obs = observer.observe_full(now)
            real = plan(obs.state)  # the state as observed: nothing virtual in it
            with _last_lock:
                _last = (obs, real)
            failure: BaseException | None = None
            if act is not None:
                try:
                    act(active_actions(real, obs.state), obs, now)
                except Exception as exc:  # the dry run still records this tick
                    failure = exc
            if dry_run:
                try:
                    dryrun.record(obs, now)
                except Exception as exc:
                    failure = failure or exc
            if failure is not None:
                raise failure
