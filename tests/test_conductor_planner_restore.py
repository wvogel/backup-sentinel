"""Queued restore tests in the conductor planner (stage 5, pure)."""

from dataclasses import replace
from datetime import timedelta

from conductor_factories import (
    DS_A,
    DS_B,
    NOW,
    backup_task,
    ds,
    guest,
    kinds,
    route,
    snap,
    state,
    sync_task,
    task,
    vsnap,
)

from app.services.conductor.model import RestoreWant
from app.services.conductor.planner import plan, restore_verdict, restore_verdicts

RECENT_GC = NOW - timedelta(days=1)


def want(run_id, vmid=100, ds_key=DS_A, ns="", scheduled=True):
    return RestoreWant(
        run_id=run_id,
        group=(ds_key[0], ds_key[1], ns, f"vm/{vmid}"),
        cluster_id=1,
        queued_at=NOW - timedelta(hours=1),
        scheduled=scheduled,
    )


def quiet(**kw):
    """A conducted DS_A whose GC is not due."""
    return ds(last_gc_end=RECENT_GC, **kw)


def _scenarios():
    g = guest(100)
    g_off = guest(101, offsite=DS_B, route_id=1)
    snaps = {g_off.target: (vsnap(NOW - timedelta(hours=30)),)}
    return [
        state([g]),
        state([g_off], datastores=[quiet(), ds(DS_B)], routes=(route(),), snaps=snaps),
        state(
            [],
            datastores=[quiet(slow=True)],
            tasks=[task("verify", 100)],
            snaps={("pbs-a", "store-a", "", "vm/100"): (snap(NOW),)},
        ),
    ]


def test_without_a_queue_the_plan_is_unchanged():
    for st in _scenarios():
        assert plan(st) == plan(replace(st, restore_queue=()))
        assert restore_verdicts(st) == ()
    # A queue on a datastore in mode off changes nothing either.
    for st in _scenarios():
        queued = replace(st, restore_queue=(want(9, ds_key=("pbs-z", "store-z")),))
        assert plan(queued) == plan(st)


def test_off_datastore_is_not_conducted():
    v = restore_verdicts(state([], datastores=[ds(mode="off")], restore_queue=(want(1),)))
    assert v[0].start and v[0].reason == "restore_not_conducted" and not v[0].hold
    assert v[0].mode == "off"


def test_unlisted_datastore_counts_as_off():
    v = restore_verdicts(state([], restore_queue=(want(1, ds_key=("pbs-z", "store-z")),)))
    assert (v[0].start, v[0].reason, v[0].mode, v[0].hold) == (True, "restore_not_conducted", "off", False)


def test_waits_while_gc_runs():
    v = restore_verdicts(state([], tasks=[task("gc")], restore_queue=(want(1),)))
    assert (v[0].start, v[0].reason, v[0].hold) == (False, "restore_wait_gc", True)
    assert v[0].mode == "active"


def test_dry_run_datastore_waits_but_does_not_hold():
    v = restore_verdicts(state([], datastores=[ds(mode="dry_run")], tasks=[task("gc")], restore_queue=(want(1),)))
    assert (v[0].start, v[0].reason, v[0].mode, v[0].hold) == (False, "restore_wait_gc", "dry_run", False)


def test_manual_run_waits_but_is_never_held():
    v = restore_verdicts(state([], tasks=[task("gc")], restore_queue=(want(1, scheduled=False),)))
    assert (v[0].start, v[0].reason, v[0].hold) == (False, "restore_wait_gc", False)


def test_slow_datastore_waits_for_anything_heavy():
    v = restore_verdicts(
        state([], datastores=[quiet(slow=True)], tasks=[task("verify", 101)], restore_queue=(want(1),))
    )
    assert v[0].reason == "restore_wait_busy_slow" and v[0].hold
    v = restore_verdicts(state([], datastores=[quiet()], tasks=[task("verify", 101)], restore_queue=(want(1),)))
    assert v[0].start and v[0].reason == "restore_start"


def test_fast_datastore_starts_beside_backup_sync_verify():
    tasks = [backup_task(101), sync_task(102, src=DS_B, dst=DS_A), task("verify", 103)]
    v = restore_verdicts(state([], datastores=[quiet(), ds(DS_B)], tasks=tasks, restore_queue=(want(1),)))
    assert v[0].start and v[0].reason == "restore_start"


def test_prune_of_the_same_group_makes_it_wait():
    v = restore_verdicts(state([], tasks=[task("prune", 100)], restore_queue=(want(1),)))
    assert v[0].reason == "restore_wait_prune" and v[0].hold
    v = restore_verdicts(state([], tasks=[task("prune", 101)], restore_queue=(want(1),)))
    assert v[0].start and v[0].reason == "restore_start"


def test_stop_pause_and_pbs_maintenance_hold_it():
    q = (want(1),)
    assert restore_verdicts(state([], global_stopped=True, restore_queue=q))[0].reason == "restore_wait_global_stop"
    paused = state([], global_pause_until=NOW + timedelta(hours=1), restore_queue=q)
    assert restore_verdicts(paused)[0].reason == "restore_wait_global_pause"
    maint = state([], pbs_maintenance={"pbs-a": NOW + timedelta(hours=1)}, restore_queue=q)
    assert restore_verdicts(maint)[0].reason == "restore_wait_pbs_maintenance"
    over = state([], datastores=[quiet()], global_pause_until=NOW - timedelta(minutes=1), restore_queue=q)
    assert restore_verdicts(over)[0].reason == "restore_start"


def test_unknown_datastore_waits():
    v = restore_verdicts(state([], datastores=[ds(known=False)], restore_queue=(want(1),)))
    assert v[0].reason == "restore_wait_unknown_datastore" and v[0].hold


def test_a_due_gc_on_an_idle_datastore_goes_before_a_waiting_restore_test():
    st = state([], datastores=[ds(last_gc_end=NOW - timedelta(days=8))], restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_wait_gc_due"
    assert [a.kind for a in plan(st)] == ["start_gc"]


def test_a_due_verify_on_a_free_slow_datastore_goes_before_a_waiting_restore_test():
    open_snaps = {("pbs-a", "store-a", "", "vm/200"): (snap(NOW - timedelta(hours=3)),)}
    st = state([], datastores=[quiet(slow=True)], snaps=open_snaps, restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_wait_verify_due"
    assert [a.kind for a in plan(st)] == ["start_verify"]
    # nothing to verify: the test starts; a fast datastore runs both side by side
    assert restore_verdicts(replace(st, snaps={}))[0].reason == "restore_start"
    fast = replace(st, datastores=(quiet(),))
    assert restore_verdicts(fast)[0].reason == "restore_start"


def test_a_due_gc_on_a_busy_fast_datastore_does_not_hold_the_restore_test():
    # GC due, a backup runs (heavy) -> GC cannot start anyway; the restore test starts beside the backup
    st = state(
        [], datastores=[ds(last_gc_end=NOW - timedelta(days=8))], tasks=[backup_task(101)], restore_queue=(want(1),)
    )
    assert restore_verdicts(st)[0].reason == "restore_start" and kinds(plan(st), "start_gc") == []


def test_only_the_first_startable_one_occupies():
    v = restore_verdicts(state([], datastores=[quiet(slow=True)], restore_queue=(want(1), want(2, vmid=101))))
    assert [(x.run_id, x.reason) for x in v] == [(1, "restore_start"), (2, "restore_wait_busy_slow")]


def test_a_due_verify_keeps_its_place_and_a_chosen_restore_test_holds_the_prune():
    snaps = {("pbs-a", "store-a", "", "vm/105"): (vsnap(NOW - timedelta(hours=3), verified=None),)}
    base = state([], datastores=[quiet(slow=True)], snaps=snaps, last_prune={k: NOW for k in snaps})
    assert kinds(plan(base), "start_verify")
    st = replace(base, restore_queue=(want(1),))
    assert kinds(plan(st), "start_verify")  # the waiting restore test does not take the verify's place
    # A chosen restore test (fast datastore: beside the verify) holds the prune of the restored group.
    pr = replace(base, datastores=(quiet(),), last_prune={}, restore_queue=(want(1, vmid=105),))
    assert restore_verdicts(pr)[0].reason == "restore_start"
    assert kinds(plan(pr), "prune") == []


def test_restore_verdict_of_a_run_not_in_the_queue_is_judged_last():
    st = state([], datastores=[quiet(slow=True)], restore_queue=(want(1),))
    assert restore_verdict(st, want(2, vmid=101)).reason == "restore_wait_busy_slow"
    assert restore_verdict(st, want(1)).reason == "restore_start"


def test_the_planner_never_aborts_a_restore():
    g = guest(100)
    st = state(
        [g], datastores=[quiet(slow=True)], tasks=[task("restore", 100, upid="UPID:r")], restore_queue=(want(1),)
    )
    actions = plan(st)
    assert kinds(actions, "abort") == []
    assert kinds(actions, "start_backup")  # backups always start, also beside a restore on a slow datastore
