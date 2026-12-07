"""Restore tests beside Backup Sentinel's own backups (stage 5 on top of stage 3, pure planner).

The rule: a backup always starts (a restore test never takes a backup slot or a node); on a SLOW datastore a
restore test waits while a backup runs there or is chosen in the same plan (`restore_wait_busy_slow`), on a
normal datastore it starts beside backups. The wait is bounded by the backup night: outside
`[start_time, night_end)` no new backup starts, so the test gets its turn. A running restore test holds back
a GC on its datastore, a new verify on a slow one and a prune of its own group - nothing else.
"""

from dataclasses import replace
from datetime import timedelta

from conductor_factories import DS_A, DS_B, NOW, backup_task, cluster, ds, guest, kinds, route, state, task, vsnap

from app.services.conductor.model import RestoreWant
from app.services.conductor.planner import backup_slots, plan, restore_verdicts

RECENT_GC = NOW - timedelta(days=1)
IN_NIGHT = replace(cluster(), night_end=NOW + timedelta(hours=4))
NIGHT_OVER = replace(cluster(), night_end=NOW - timedelta(minutes=1))


def want(run_id, vmid=100, ds_key=DS_A, scheduled=True):
    return RestoreWant(run_id, (ds_key[0], ds_key[1], "", f"vm/{vmid}"), 1, NOW - timedelta(hours=1), scheduled)


def restore_running(vmid=100, ds_key=DS_A):
    """How the observer shows a restore run reading from the PBS (restore_gate.running_tasks)."""
    return task("restore", vmid, ds_key=ds_key, ours=False, upid=f"restore-run:{vmid}")


def due_guest(vmid=101, node="pve-node-1"):
    return guest(vmid, node)  # never backed up: due tonight


# --- (a) a queued restore test and the night's backups ---


def test_slow_datastore_a_backup_chosen_in_the_same_plan_makes_the_restore_test_wait():
    st = state([due_guest()], datastores=[ds(slow=True, last_gc_end=RECENT_GC)], clusters=[IN_NIGHT])
    st = replace(st, restore_queue=(want(1),))
    assert [a.group for a in kinds(plan(st), "start_backup")] == ["vm/101"]
    v = restore_verdicts(st)[0]
    assert (v.start, v.reason, v.hold) == (False, "restore_wait_busy_slow", True)


def test_slow_datastore_a_running_backup_makes_the_restore_test_wait():
    st = state([], datastores=[ds(slow=True, last_gc_end=RECENT_GC)], tasks=[backup_task(102)])
    st = replace(st, restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_wait_busy_slow"


def test_an_own_backup_just_ended_and_not_settled_holds_a_slow_datastore_like_a_running_one():
    # observer._unsettled_own: an occupying backup without UPID for at most five minutes
    unsettled = task("backup", 102, node_name="pve-node-1", ours=False, cluster_id=1)
    st = state([], datastores=[ds(slow=True, last_gc_end=RECENT_GC)], tasks=[unsettled])
    assert restore_verdicts(replace(st, restore_queue=(want(1),)))[0].reason == "restore_wait_busy_slow"


def test_an_open_backup_group_alone_occupies_nothing_for_the_restore_test():
    # after the five minutes only the guest waits (State.open_backup_groups): the datastore is free
    st = state([], datastores=[ds(slow=True, last_gc_end=RECENT_GC)])
    st = replace(st, open_backup_groups=frozenset({("pbs-a", "store-a", "", "vm/102")}), restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_start"


def test_normal_datastore_the_restore_test_starts_beside_the_nights_backups():
    running = backup_task(102, "pve-node-2")
    st = state([due_guest()], datastores=[ds(last_gc_end=RECENT_GC)], clusters=[IN_NIGHT], tasks=[running])
    st = replace(st, restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_start"
    assert [a.group for a in kinds(plan(st), "start_backup")] == ["vm/101"]


def test_after_the_night_window_no_backup_starts_and_the_restore_test_gets_its_turn():
    # the bound of the wait: the guest is still due, but outside the night window nothing new starts
    st = state([due_guest()], datastores=[ds(slow=True, last_gc_end=RECENT_GC)], clusters=[NIGHT_OVER])
    st = replace(st, restore_queue=(want(1),))
    assert kinds(plan(st), "start_backup") == []
    assert restore_verdicts(st)[0].reason == "restore_start"


def test_a_dry_run_clusters_due_guest_takes_nothing_from_the_real_restore_verdict():
    # the gate judges engine.real_state: a dry-run cluster's guest is planned only virtually
    from app.services.conductor import engine

    dry = replace(IN_NIGHT, mode="dry_run")
    st = state([due_guest()], datastores=[ds(slow=True, last_gc_end=RECENT_GC)], clusters=[dry])
    st = replace(st, restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_wait_busy_slow"  # the dry run's own view
    assert restore_verdicts(engine.real_state(st))[0].reason == "restore_start"


# --- (b) a running restore test and the backup planner ---


def test_backups_always_start_beside_a_running_restore_test_on_a_slow_datastore():
    st = state(
        [due_guest(101, "pve-node-1"), due_guest(102, "pve-node-2")],
        datastores=[ds(slow=True, last_gc_end=RECENT_GC)],
        clusters=[IN_NIGHT],
        tasks=[restore_running(100)],
    )
    started = sorted(a.group for a in kinds(plan(st), "start_backup"))
    assert len(started) == backup_slots(ds(slow=True)) == 2
    assert started == ["vm/101", "vm/102"]


def test_a_running_restore_test_holds_back_gc_slow_verify_and_its_groups_prune_only():
    old = vsnap(NOW - timedelta(days=40), verified=None)
    snaps = {("pbs-a", "store-a", "", "vm/100"): (old,), ("pbs-a", "store-a", "", "vm/101"): (old,)}
    base = dict(snaps=snaps, tasks=[restore_running(100)])
    slow = state([], datastores=[ds(slow=True, last_gc_end=NOW - timedelta(days=9))], **base)
    actions = plan(slow)
    assert kinds(actions, "start_gc") == []
    assert kinds(actions, "start_verify") == []
    assert [a.group for a in kinds(actions, "prune")] == ["vm/101"]
    fast = state([], datastores=[ds(last_gc_end=RECENT_GC)], **base)
    assert [a.group for a in kinds(plan(fast), "start_verify")] != []  # a normal datastore keeps verifying
    assert all(a.kind != "abort" for a in plan(slow))  # the planner never aborts anything for a restore test


def test_a_running_restore_test_does_not_hold_back_a_pull_from_its_datastore():
    # sync rules are unchanged: a pull's end on a slow datastore waits only for a backup or verify
    g = guest(101, offsite=DS_B, route_id=1)
    st = state(
        [g],
        datastores=[ds(slow=True, last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)],
        clusters=[NIGHT_OVER],
        routes=(route(),),
        snaps={g.target: (vsnap(NOW - timedelta(hours=30)),)},
        tasks=[restore_running(100)],
    )
    assert [a.group for a in kinds(plan(st), "start_sync")] == ["vm/101"]
