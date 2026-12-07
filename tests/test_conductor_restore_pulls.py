"""Restore tests beside Backup Sentinel's own pulls (stage 5 on top of stage 4, pure planner).

A restore test reads its SOURCE datastore; a pull reads its source datastore too (and writes the offsite
one). The rule: a pull goes first (backup > sync > restore test). On a SLOW datastore a queued restore test
waits while a pull reads out of it or writes into it - running, chosen in the same plan, or ended and not yet
settled (`restore_wait_busy_slow`: one heavy thing); on a normal datastore it starts beside the pull. A
running restore test never holds a pull back (sync rules unchanged: a slow pull end waits only for a backup or
a verify), so on a slow datastore the pull runs beside the restore test and the NEXT restore test waits.
"""

from dataclasses import replace
from datetime import timedelta

from conductor_factories import DS_A, DS_B, NOW, cluster, ds, guest, kinds, route, state, sync_task, task, vsnap

from app.services.conductor.model import RestoreWant
from app.services.conductor.planner import plan, restore_verdicts

RECENT_GC = NOW - timedelta(days=1)
NIGHT_OVER = replace(cluster(), night_end=NOW - timedelta(minutes=1))  # no backup gets in the way


def want(run_id=1, vmid=100, ds_key=DS_A):
    return RestoreWant(run_id, (ds_key[0], ds_key[1], "", f"vm/{vmid}"), 1, NOW - timedelta(hours=1), True)


def pull_state(*, slow_src=False, tasks=(), restore_queue=()):
    """Guest 101 due for its pull DS_A -> DS_B on an active route."""
    g = guest(101, offsite=DS_B, route_id=1)
    st = state(
        [g],
        datastores=[ds(slow=slow_src, last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)],
        clusters=[NIGHT_OVER],
        routes=(route(mode="active"),),
        snaps={g.target: (vsnap(NOW - timedelta(hours=30)),)},
        tasks=tasks,
    )
    return replace(st, restore_queue=tuple(restore_queue))


def pulls(st):
    return [a.group for a in kinds(plan(st), "start_sync")]


def test_slow_source_a_pull_chosen_in_the_same_plan_goes_first_and_the_restore_test_waits():
    st = pull_state(slow_src=True, restore_queue=(want(),))
    assert pulls(st) == ["vm/101"]
    v = restore_verdicts(st)[0]
    assert (v.start, v.reason, v.hold) == (False, "restore_wait_busy_slow", True)


def test_slow_source_a_running_pull_out_of_it_makes_the_restore_test_wait():
    st = pull_state(slow_src=True, tasks=[sync_task(102, src=DS_A, dst=DS_B)], restore_queue=(want(),))
    assert restore_verdicts(st)[0].reason == "restore_wait_busy_slow"


def test_an_own_pull_ended_and_not_settled_holds_a_slow_source_like_a_running_one():
    # observer._unsettled_own: an occupying sync without UPID for at most five minutes
    unsettled = task("sync", 102, ds_key=DS_B, src=DS_A, ours=False)
    st = pull_state(slow_src=True, tasks=[unsettled], restore_queue=(want(),))
    assert restore_verdicts(st)[0].reason == "restore_wait_busy_slow"


def test_normal_source_the_restore_test_starts_beside_the_pull():
    st = pull_state(restore_queue=(want(),))
    assert pulls(st) == ["vm/101"]
    assert restore_verdicts(st)[0].reason == "restore_start"


def test_a_slow_offsite_datastore_a_pull_into_it_makes_a_restore_test_from_it_wait():
    # a restore test reading the OFFSITE datastore (its source is the copy) waits for the pull writing there
    g = guest(101, offsite=DS_B, route_id=1)
    st = state(
        [g],
        datastores=[ds(last_gc_end=RECENT_GC), ds(DS_B, slow=True, last_gc_end=RECENT_GC)],
        clusters=[NIGHT_OVER],
        tasks=[sync_task(101, src=DS_A, dst=DS_B)],
    )
    assert restore_verdicts(replace(st, restore_queue=(want(ds_key=DS_B),)))[0].reason == "restore_wait_busy_slow"


def test_a_running_restore_test_on_a_slow_source_does_not_hold_the_pull_back():
    restore = task("restore", 100, ds_key=DS_A, ours=False, upid="restore-run:7")
    st = pull_state(slow_src=True, tasks=[restore], restore_queue=(want(2, vmid=103),))
    assert pulls(st) == ["vm/101"]  # the pull starts beside the running test
    assert restore_verdicts(st)[0].reason == "restore_wait_busy_slow"  # the next test waits
    assert all(a.kind != "abort" for a in plan(st))


# --- a pull's `reader` on the source PBS is the pull, not a restore test (live fact F3) ---


def _reader(vmid=101, ds_key=DS_A, ns=""):
    """How the observer shows a PBS `reader` task (pbs.RUNNING_KINDS: reader -> restore)."""
    return task("restore", vmid, ds_key=ds_key, ns=ns, ours=False, upid=f"UPID:pbs-a:reader:{vmid}")


def _own_pull(vmid=101, *, ended=False):
    return {
        "kind": "sync", "pbs_host": DS_B[0], "store": DS_B[1], "ns": "", "grp": f"vm/{vmid}",
        "src_host": DS_A[0], "src_store": DS_A[1], "src_ns": "", "ended_at": NOW if ended else None,
    }  # fmt: skip


def test_the_reader_of_an_own_open_pull_is_dropped():
    from app.services.conductor import restore_gate

    kept = restore_gate.without_pull_readers([_reader()], [_own_pull()])
    assert kept == []
    # an ended pull, another group or another namespace: a real reader (a restore) stays
    assert restore_gate.without_pull_readers([_reader()], [_own_pull(ended=True)]) == [_reader()]
    assert restore_gate.without_pull_readers([_reader(102)], [_own_pull()]) == [_reader(102)]
    assert restore_gate.without_pull_readers([_reader(ns="prod")], [_own_pull()]) == [_reader(ns="prod")]


def test_a_reader_beside_a_running_sync_out_of_its_datastore_is_the_pull():
    from app.services.conductor import restore_gate

    slot_run = sync_task(None, src=DS_A, dst=DS_B)  # a slot job's run: per namespace, no group yet
    assert restore_gate.without_pull_readers([slot_run, _reader()], []) == [slot_run]
    named = sync_task(101, src=DS_A, dst=DS_B)
    assert restore_gate.without_pull_readers([named, _reader(102)], []) == [named, _reader(102)]
    other_src = sync_task(None, src=DS_B, dst=DS_A)
    assert restore_gate.without_pull_readers([other_src, _reader()], []) == [other_src, _reader()]


def test_a_restore_tests_own_task_is_never_dropped_and_the_pull_still_occupies_the_source():
    from app.services.conductor import restore_gate

    run = task("restore", 101, ds_key=DS_A, ours=False, upid="restore-run:7")
    pull = sync_task(101, src=DS_A, dst=DS_B)
    assert restore_gate.without_pull_readers([pull, run], [_own_pull()]) == [pull, run]
    # with the reader dropped, the slow source is still busy through the pull: a GC there does not start
    st = state([], datastores=[ds(slow=True, last_gc_end=NOW - timedelta(days=9)), ds(DS_B, last_gc_end=RECENT_GC)])
    st = replace(st, tasks=tuple(restore_gate.without_pull_readers([pull, _reader()], [_own_pull()])))
    assert [t.kind for t in st.tasks] == ["sync"]
    assert kinds(plan(st), "start_gc") == []
