"""Datastore duties of the conductor planner: prune, GC, verify (pure)."""

import copy
from dataclasses import replace
from datetime import timedelta

from conductor_factories import (
    DAY_START,
    DS_A,
    DS_B,
    KEEP,
    NOW,
    backup_task,
    cluster,
    ds,
    guest,
    kinds,
    node,
    route,
    snap,
    started,
    state,
    sync_task,
    task,
    vsnap,
)

from app.services.conductor.model import Action
from app.services.conductor.planner import MAX_PRUNES_PER_DATASTORE, plan

RECENT_GC = NOW - timedelta(days=1)
DONE_TODAY = DAY_START + timedelta(minutes=30)  # a backup that ended today: not due


def key(vmid, ds_key=DS_A, ns=""):
    return (ds_key[0], ds_key[1], ns, f"vm/{vmid}")


def unverified(time):
    return vsnap(time, verified=None)


def maint(snaps=None, *, guests=(), datastores=None, last_prune=None, **kw):
    """A state for datastore duties: by default GC is not due on DS_A."""
    return state(
        list(guests),
        datastores=datastores or [ds(last_gc_end=RECENT_GC)],
        snaps=snaps or {},
        last_prune=last_prune or {},
        **kw,
    )


def pruned_now(snaps):
    """last_prune that makes every group in `snaps` already pruned."""
    return {k: max(s.time for s in v) for k, v in snaps.items()}


# --- GC ---


def test_gc_due_and_idle_starts():
    st = maint(datastores=[ds(last_gc_end=NOW - timedelta(days=8))])
    assert plan(st) == [Action(kind="start_gc", ds=DS_A)]


def test_gc_due_exactly_at_interval_and_never_run():
    assert kinds(plan(maint(datastores=[ds(last_gc_end=NOW - timedelta(days=7))])), "start_gc")
    assert not plan(maint(datastores=[ds(last_gc_end=NOW - timedelta(days=7) + timedelta(seconds=1))]))
    assert kinds(plan(maint(datastores=[ds(last_gc_end=None)])), "start_gc")
    assert kinds(plan(maint(datastores=[ds(last_gc_end=NOW - timedelta(days=2), gc_interval_days=2)])), "start_gc")


def test_gc_not_started_while_backup_runs():
    due_gc = [ds(last_gc_end=None)]
    assert plan(maint(datastores=due_gc, tasks=[backup_task(900, "pve-node-9", ours=False, cluster_id=None)])) == []
    chosen = plan(maint(guests=[guest(100)], datastores=due_gc))  # a backup chosen in this plan
    assert started(chosen) and not kinds(chosen, "start_gc")


def test_gc_waits_for_verify():
    due_gc = [ds(last_gc_end=None)]
    assert plan(maint(datastores=due_gc, tasks=[task("verify", 100, ours=False)])) == []
    assert plan(maint(datastores=due_gc, tasks=[task("verify", 100)])) == []


def test_gc_waits_for_sync_restore_and_other_gc():
    due_gc = [ds(last_gc_end=None)]
    for running in (
        task("sync", 100, ds_key=DS_A, src=DS_B),  # DS_A is the target
        task("sync", 100, ds_key=DS_B, src=DS_A),  # DS_A is the source
        task("restore", 100),
        task("gc", ours=False),
    ):
        assert plan(maint(datastores=due_gc, tasks=[running])) == [], running


def test_gc_waits_for_a_running_prune():
    due_gc = [ds(last_gc_end=None)]
    assert plan(maint(datastores=due_gc, tasks=[task("prune", 100)])) == []
    assert plan(maint(datastores=due_gc, tasks=[task("prune", 100, ours=False)])) == []
    other = [task("prune", 100, ds_key=DS_B)]  # another datastore's prune does not block this one
    assert plan(maint(datastores=due_gc, tasks=other)) == [Action(kind="start_gc", ds=DS_A)]


def test_gc_not_started_when_prune_emitted_in_this_plan():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),)}
    due_gc = [ds(last_gc_end=None)]
    assert [a.kind for a in plan(maint(snaps, datastores=due_gc))] == ["prune"]
    assert [a.kind for a in plan(maint(snaps, datastores=due_gc, last_prune=pruned_now(snaps)))] == ["start_gc"]


def test_gc_never_aborted_when_backup_due():
    gc = task("gc", upid="UPID:gc")
    actions = plan(maint(guests=[guest(100)], datastores=[ds(slow=True, last_gc_end=None)], tasks=[gc]))
    assert started(actions) == [("pve-node-1", "vm/100")]
    assert [a.kind for a in actions] == ["start_backup"]  # no abort, no second GC


def test_only_one_gc_or_verify_per_datastore():
    snaps = {key(100): (unverified(NOW - timedelta(days=1)),), key(101): (unverified(NOW - timedelta(days=2)),)}
    lp = pruned_now(snaps)
    due_gc = [ds(last_gc_end=None)]
    # Both due, nothing running: the due GC outranks a new verify.
    assert [a.kind for a in plan(maint(snaps, datastores=due_gc, last_prune=lp))] == ["start_gc"]
    # GC not due: one verify.
    not_due = [ds(last_gc_end=RECENT_GC)]
    assert [a.kind for a in plan(maint(snaps, datastores=not_due, last_prune=lp))] == ["start_verify"]
    # A GC runs: no verify, no second GC.
    assert plan(maint(snaps, datastores=due_gc, last_prune=lp, tasks=[task("gc")])) == []
    # A verify runs: no second verify, no GC.
    assert plan(maint(snaps, datastores=due_gc, last_prune=lp, tasks=[task("verify", 100)])) == []


def test_datastore_duties_need_active_known_and_reachable_pbs():
    snaps = {key(100): (unverified(NOW - timedelta(days=1)),)}
    full = {"snaps": snaps}
    assert {a.kind for a in plan(maint(**full))} == {"start_verify"}  # its prune waits for the verify
    for blocked in (
        maint(**full, datastores=[ds(mode="off", last_gc_end=None)]),
        maint(**full, datastores=[ds(known=False, last_gc_end=None)]),
        maint(**full, datastores=[ds(last_gc_end=None)], pbs_maintenance={"pbs-a": NOW + timedelta(hours=1)}),
        maint(**full, datastores=[ds(last_gc_end=None)], global_stopped=True),
        maint(**full, datastores=[ds(last_gc_end=None)], global_pause_until=NOW + timedelta(minutes=5)),
        maint(**full, datastores=[ds(DS_B, last_gc_end=RECENT_GC)]),  # DS_A not in the state
    ):
        assert plan(blocked) == []
    dry = maint(**full, datastores=[ds(mode="dry_run", last_gc_end=None)])
    assert plan(dry) == plan(maint(**full, datastores=[ds(last_gc_end=None)]))


def test_cluster_switches_do_not_hold_datastore_duties():
    st = maint(
        datastores=[ds(last_gc_end=None)],
        clusters=[cluster(stopped=True, pause_until=NOW + timedelta(hours=1))],
    )
    assert plan(st) == [Action(kind="start_gc", ds=DS_A)]


# --- prune ---


def test_prune_after_new_snapshot_whoever_wrote_it():
    k = key(777, ns="tenant")  # a group of no known guest
    newest = NOW - timedelta(hours=2)
    snaps = {k: (vsnap(NOW - timedelta(days=3)), vsnap(newest))}
    pruned = [Action(kind="prune", ds=DS_A, ns="tenant", group="vm/777", keep=KEEP)]
    assert plan(maint(snaps)) == pruned  # never pruned
    assert plan(maint(snaps, last_prune={k: newest - timedelta(seconds=1)})) == pruned
    assert plan(maint(snaps, last_prune={k: newest})) == []
    assert plan(maint({k: ()})) == []  # a group without snapshots


def test_prune_deferred_during_gc():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),)}
    assert plan(maint(snaps, tasks=[task("gc", ours=False)])) == []


def test_prune_skipped_while_restore_of_group():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),), key(101): (vsnap(NOW - timedelta(hours=1)),)}
    actions = plan(maint(snaps, tasks=[task("restore", 100)]))
    assert [(a.kind, a.group) for a in actions] == [("prune", "vm/101")]


def test_prune_skipped_while_backup_or_sync_of_group():
    snaps = {
        key(100): (vsnap(NOW - timedelta(hours=1)),),
        key(101): (vsnap(NOW - timedelta(hours=1)),),
        key(102): (vsnap(NOW - timedelta(hours=1)),),
    }
    running = [backup_task(100, "pve-node-9", ours=False, cluster_id=None), task("sync", 101, ds_key=DS_A, src=DS_B)]
    actions = plan(maint(snaps, tasks=running, datastores=[ds(last_gc_end=RECENT_GC), ds(DS_B)]))
    assert [(a.kind, a.group) for a in actions if a.kind == "prune"] == [("prune", "vm/102")]


def test_prune_skipped_for_group_whose_backup_is_chosen_in_this_plan():
    g = guest(100)
    snaps = {g.target: (vsnap(DAY_START - timedelta(days=1)),)}
    actions = plan(maint(snaps, guests=[g]))
    assert started(actions) and not kinds(actions, "prune")


def test_prune_max_20_oldest_last_prune_first():
    assert MAX_PRUNES_PER_DATASTORE == 20
    snaps = {key(v): (vsnap(NOW - timedelta(minutes=1)),) for v in range(100, 125)}
    # 100..104 never pruned; 105..124 pruned, 124 longest ago.
    last = {key(v): NOW - timedelta(days=v - 100) for v in range(105, 125)}
    actions = kinds(plan(maint(snaps, last_prune=last)), "prune")
    assert len(actions) == 20
    expected = [f"vm/{v}" for v in range(100, 105)] + [f"vm/{v}" for v in range(124, 109, -1)]
    assert [a.group for a in actions] == expected


def test_prune_limit_is_per_datastore():
    snaps = {key(v, d): (vsnap(NOW - timedelta(minutes=1)),) for v in range(100, 125) for d in (DS_A, DS_B)}
    actions = plan(maint(snaps, datastores=[ds(last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]))
    prunes = kinds(actions, "prune")
    assert sum(a.ds == DS_A for a in prunes) == 20
    assert sum(a.ds == DS_B for a in prunes) == 20


def test_running_prune_of_group_is_not_doubled():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),)}
    assert plan(maint(snaps, tasks=[task("prune", 100)])) == []


# --- verify ---


def test_verify_order_longest_group_first():
    """The group whose last successful verify ran longest goes first; without a duration on record a group
    counts as one hour."""
    snaps = {key(100): (unverified(NOW - timedelta(days=2)),), key(200): (unverified(NOW - timedelta(days=40)),)}
    st = maint(snaps, last_prune=pruned_now(snaps), verify_est_s={key(100): 9 * 3600})
    assert [a.group for a in plan(st)] == ["vm/100"]
    assert [a.group for a in plan(replace(st, verify_est_s={}))] == ["vm/200"]  # equal: the oldest open snapshot


def test_a_guest_with_an_offsite_route_has_no_preference():
    a = guest(100, "pve-node-1", offsite=DS_B, route_id=1)
    b = guest(101, "pve-node-2")
    snaps = {a.target: (unverified(DONE_TODAY + timedelta(minutes=5)),), b.target: (unverified(DONE_TODAY),)}
    actions = plan(maint(snaps, guests=[a, b], last_prune=pruned_now(snaps)))
    assert [(x.kind, x.group) for x in actions] == [("start_verify", "vm/101")]  # the older open snapshot


def test_offsite_guest_with_verified_newest_falls_into_oldest_first_class():
    off = guest(100, offsite=DS_B, route_id=1)
    snaps = {
        off.target: (unverified(NOW - timedelta(days=10)), vsnap(DONE_TODAY)),
        key(200): (unverified(NOW - timedelta(days=5)),),
    }
    actions = plan(maint(snaps, guests=[off], last_prune=pruned_now(snaps)))
    assert [(x.kind, x.group) for x in actions] == [("start_verify", "vm/100")]  # 10 days beats 5 days
    snaps[key(200)] = (unverified(NOW - timedelta(days=11)),)
    actions = plan(maint(snaps, guests=[off], last_prune=pruned_now(snaps)))
    assert [(x.kind, x.group) for x in actions] == [("start_verify", "vm/200")]


def test_other_groups_oldest_unverified_first_ties_by_group_key():
    t = NOW - timedelta(days=3)
    snaps = {key(300): (unverified(t),), key(200): (unverified(t),), key(400): (unverified(t + timedelta(hours=1)),)}
    actions = plan(maint(snaps, last_prune=pruned_now(snaps)))
    assert [(x.kind, x.group) for x in actions] == [("start_verify", "vm/200")]


def test_outdated_after_recheck_days():
    """PBS's rule: outdated once floor(age in days) > the re-check age."""
    t = NOW - timedelta(days=40)

    def planned(age, recheck=30):
        snaps = {key(100): (vsnap(t, verified=NOW - age),)}
        dss = [ds(last_gc_end=RECENT_GC, recheck_days=recheck)]
        return bool(kinds(plan(maint(snaps, datastores=dss, last_prune=pruned_now(snaps))), "start_verify"))

    assert not planned(timedelta(days=30))
    assert not planned(timedelta(days=30, hours=23))
    assert planned(timedelta(days=31))
    assert not planned(timedelta(days=7), recheck=7)
    assert planned(timedelta(days=8), recheck=7)


def test_one_verify_per_datastore_per_plan():
    snaps = {key(v, d): (unverified(NOW - timedelta(days=1)),) for v in (100, 101) for d in (DS_A, DS_B)}
    dss = [ds(last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]
    actions = plan(maint(snaps, datastores=dss, last_prune=pruned_now(snaps)))
    assert sorted((a.ds, a.group) for a in actions) == [(DS_A, "vm/100"), (DS_B, "vm/100")]
    assert all(a.kind == "start_verify" for a in actions)


def test_fast_store_verify_alongside_backup():
    g = guest(100)
    snaps = {key(200): (unverified(NOW - timedelta(days=1)),)}
    actions = plan(maint(snaps, guests=[g], last_prune=pruned_now(snaps)))
    assert [a.kind for a in actions] == ["start_backup", "start_verify"]
    running = plan(maint(snaps, last_prune=pruned_now(snaps), tasks=[backup_task(900, "pve-node-9")]))
    assert [a.kind for a in running] == ["start_verify"]


def test_a_verify_on_a_slow_store_is_not_aborted_for_a_backup():
    g = guest(100)
    verify = task("verify", 200, ns="tenant", upid="UPID:pbs-a:verify")
    slow = [ds(slow=True, last_gc_end=RECENT_GC)]
    actions = plan(maint(guests=[g], datastores=slow, tasks=[verify]))
    assert actions == [
        Action(
            kind="start_backup", ds=DS_A, ns="", group="vm/100", node="pve-node-1", cluster_id=1, reason="due_daily"
        ),
    ]


def test_beside_a_verify_a_slow_store_takes_one_backup_writer():
    guests = [guest(100, "pve-node-1"), guest(101, "pve-node-2")]
    verify = task("verify", 200, upid="UPID:pbs-a:verify")
    slow, fast = [ds(slow=True, last_gc_end=RECENT_GC)], [ds(last_gc_end=RECENT_GC)]
    assert [a.group for a in plan(maint(guests=guests, datastores=slow, tasks=[verify]))] == ["vm/100"]
    assert [a.group for a in plan(maint(guests=guests, datastores=slow))] == ["vm/100", "vm/101"]  # no verify: two
    assert [a.group for a in plan(maint(guests=guests, datastores=fast, tasks=[verify]))] == ["vm/100", "vm/101"]


def test_slow_store_verify_abort_only_for_ours_and_only_when_backup_starts():
    g = guest(100)
    slow = [ds(slow=True, last_gc_end=RECENT_GC)]
    foreign = task("verify", 200, upid="UPID:foreign", ours=False)
    assert [a.kind for a in plan(maint(guests=[g], datastores=slow, tasks=[foreign]))] == ["start_backup"]
    ours = task("verify", 200, upid="UPID:ours")
    assert plan(maint(datastores=slow, tasks=[ours])) == []  # no backup starts: verify keeps running
    fast = [ds(last_gc_end=RECENT_GC)]
    assert [a.kind for a in plan(maint(guests=[g], datastores=fast, tasks=[ours]))] == ["start_backup"]
    other_ds = [ds(slow=True, last_gc_end=RECENT_GC), ds(DS_B, slow=True, last_gc_end=RECENT_GC)]
    on_b = guest(101, ds=DS_B)
    assert [a.kind for a in plan(maint(guests=[on_b], datastores=other_ds, tasks=[ours]))] == ["start_backup"]


def test_an_own_verify_keeps_running_beside_an_observed_backup():
    verify = task("verify", 200, upid="UPID:pbs-a:verify")
    foreign_backup = backup_task(900, "pve-node-9", ours=False)
    for stores in ([ds(slow=True, last_gc_end=RECENT_GC)], [ds(last_gc_end=RECENT_GC)]):
        assert plan(maint(datastores=stores, tasks=[verify, foreign_backup])) == []


def test_planner_never_aborts_backup_gc_prune_restore():
    g = guest(100, "pve-node-1")
    slow = [ds(slow=True, last_gc_end=None)]
    running = [
        backup_task(900, "pve-node-9", cluster_id=2),
        task("gc", upid="UPID:gc"),
        task("prune", 300, upid="UPID:prune"),
        task("restore", 400, upid="UPID:restore"),
    ]
    actions = plan(
        maint(
            guests=[g],
            datastores=slow,
            tasks=running,
            clusters=[cluster(stopped=False), cluster(2, stopped=True)],
            global_pause_until=None,
        )
    )
    assert not kinds(actions, "abort")


def test_stop_and_pause_never_cause_an_abort():
    verify = task("verify", 200, upid="UPID:v")
    sync = task("sync", 300, ds_key=DS_B, src=DS_A, upid="UPID:s")
    st = maint(
        datastores=[ds(slow=True, last_gc_end=RECENT_GC), ds(DS_B)],
        tasks=[verify, sync],
        clusters=[cluster(stopped=True)],
        global_stopped=True,
        routes=(route(),),
    )
    assert plan(st) == []


def test_slow_store_verify_starts_beside_one_pull_only():
    snaps = {key(200): (unverified(NOW - timedelta(days=1)),)}
    lp = pruned_now(snaps)
    slow = [ds(slow=True, last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]
    reading = task("sync", 300, ds_key=DS_B, src=DS_A)  # reading from the slow datastore
    writing = task("sync", 301, ds_key=DS_A, src=DS_B)  # writing into it
    for running in ([reading, writing], [backup_task(900, "pve-node-9")], [task("restore", 300)]):
        assert plan(maint(snaps, datastores=slow, last_prune=lp, tasks=running)) == [], running
    for one in (reading, writing):  # beside exactly one pull the verify starts
        assert kinds(plan(maint(snaps, datastores=slow, last_prune=lp, tasks=[one])), "start_verify"), one
    assert kinds(plan(maint(snaps, datastores=slow, last_prune=lp)), "start_verify")
    fast = [ds(last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]
    sync = task("sync", 300, ds_key=DS_B, src=DS_A)
    assert kinds(plan(maint(snaps, datastores=fast, last_prune=lp, tasks=[sync])), "start_verify")


# --- shared datastores ---


def test_two_clusters_one_datastore_counted_once():
    running = backup_task(900, "pve-node-9", cluster_id=1)
    a = guest(100, "pve-node-1", cluster_id=1, inc=60)
    b = guest(200, "pve-node-1", cluster_id=2, inc=120)
    c = guest(201, "pve-node-2", cluster_id=2, inc=180)
    st = maint(
        guests=[a, b, c],
        clusters=[cluster(1), cluster(2)],
        tasks=[running],
        datastores=[ds(last_gc_end=None)],
    )
    actions = plan(st)
    assert [(x.cluster_id, x.group) for x in actions] == [(1, "vm/100")]  # 1 running + 1 = both slots
    # The datastore exists once: one GC for both clusters when idle.
    idle = maint(clusters=[cluster(1), cluster(2)], datastores=[ds(last_gc_end=None)])
    assert plan(idle) == [Action(kind="start_gc", ds=DS_A)]


# --- purity ---


def _rich_state():
    g = guest(100, "pve-node-1", offsite=DS_B, route_id=1)
    snaps = {
        g.target: (snap(DAY_START - timedelta(days=1), verified=NOW - timedelta(days=2)),),
        key(200): (unverified(NOW - timedelta(days=3)),),
        key(300, DS_B): (vsnap(NOW - timedelta(hours=1)),),
    }
    return state(
        [g, guest(101, "pve-node-2")],
        datastores=[ds(slow=True, last_gc_end=None), ds(DS_B, last_gc_end=None)],
        snaps=snaps,
        tasks=[task("verify", 200, upid="UPID:v"), task("sync", 400, ds_key=DS_B, src=DS_A, upid="UPID:s")],
        routes=(route(window_open=False),),
        last_prune={key(200): NOW - timedelta(days=5)},
    )


def test_deterministic_and_no_duplicates():
    st = _rich_state()
    first, second = plan(st), plan(st)
    assert first == second
    assert len(first) == len(set(first))
    assert {a.kind for a in first} >= {"start_backup", "abort", "prune"}


def test_inputs_not_mutated():
    st = _rich_state()
    before = copy.deepcopy(st)
    plan(st)
    assert st == before


# --- fix round: overdue GC first, back-off, resume ---


def test_due_gc_outranks_verify_backlog():
    snaps = {key(v): (unverified(NOW - timedelta(days=v - 99)),) for v in range(100, 110)}
    due_gc = [ds(last_gc_end=None)]
    # Idle, everything pruned: GC instead of the next verify.
    assert plan(maint(snaps, datastores=due_gc, last_prune=pruned_now(snaps))) == [Action(kind="start_gc", ds=DS_A)]
    # Prunes pending: they go first, GC next cycle, still no verify.
    assert {a.kind for a in plan(maint(snaps, datastores=due_gc))} == {"prune"}
    # A running verify finishes on its own (no abort), nothing new starts.
    assert (
        plan(maint(snaps, datastores=due_gc, last_prune=pruned_now(snaps), tasks=[task("verify", 100, upid="U")])) == []
    )
    # GC running: no verify (unchanged).
    assert plan(maint(snaps, datastores=due_gc, last_prune=pruned_now(snaps), tasks=[task("gc")])) == []


def test_verify_held_back_is_skipped_for_the_next_group():
    snaps = {key(100): (unverified(NOW - timedelta(days=5)),), key(101): (unverified(NOW - timedelta(days=1)),)}
    lp = pruned_now(snaps)
    held = {("verify", key(100)): NOW + timedelta(hours=1)}
    assert [(a.kind, a.group) for a in plan(maint(snaps, last_prune=lp, not_before=held))] == [
        ("start_verify", "vm/101")
    ]
    past = {("verify", key(100)): NOW}
    assert [(a.kind, a.group) for a in plan(maint(snaps, last_prune=lp, not_before=past))] == [
        ("start_verify", "vm/100")
    ]


def test_prune_held_back_is_skipped_and_does_not_block_gc():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),), key(101): (vsnap(NOW - timedelta(hours=1)),)}
    held = {("prune", key(100)): NOW + timedelta(minutes=10)}
    assert [(a.kind, a.group) for a in plan(maint(snaps, not_before=held))] == [("prune", "vm/101")]
    only = {key(100): snaps[key(100)]}
    due_gc = [ds(last_gc_end=None)]
    assert plan(maint(only, datastores=due_gc, not_before=held)) == [Action(kind="start_gc", ds=DS_A)]
    expired = {("prune", key(100)): NOW - timedelta(seconds=1)}
    assert [a.kind for a in plan(maint(only, datastores=due_gc, not_before=expired))] == ["prune"]


def test_verify_and_prune_of_one_group_not_in_one_plan():
    snaps = {key(100): (unverified(NOW - timedelta(days=1)),)}
    actions = plan(maint(snaps))  # never pruned, unverified
    assert [(a.kind, a.group) for a in actions] == [("start_verify", "vm/100")]
    running = plan(maint(snaps, tasks=[task("verify", 100, ours=False)]))
    assert running == []


def test_abort_needs_an_upid():
    g = guest(100)
    no_upid = task("verify", 200, upid="")
    slow = [ds(slow=True, last_gc_end=RECENT_GC)]
    assert [a.kind for a in plan(maint(guests=[g], datastores=slow, tasks=[no_upid]))] == ["start_backup"]


def test_verify_aborted_on_slow_store_is_planned_again_when_idle():
    slow = [ds(slow=True, last_gc_end=RECENT_GC)]
    snaps = {key(200): (unverified(NOW - timedelta(days=2)),)}
    lp = pruned_now(snaps)
    backup = backup_task(100, "pve-node-1")
    # Cycle 1: the backup starts, the verify is aborted (see the abort test).
    # Cycle 2: the backup still runs, the verify is gone: nothing new on the slow store.
    assert plan(maint(snaps, datastores=slow, last_prune=lp, tasks=[backup])) == []
    # Cycle 3: idle again: the same group's verify is planned again.
    assert plan(maint(snaps, datastores=slow, last_prune=lp)) == [
        Action(kind="start_verify", ds=DS_A, ns="", group="vm/200", outdated_after_days=30, read_threads=2)
    ]


# --- fix round 2: a due GC holds verify only while the datastore is free ---


def test_due_gc_holds_verify_only_while_datastore_is_free():
    snaps = {key(200): (unverified(NOW - timedelta(days=2)),)}
    lp = pruned_now(snaps)
    due_gc = [ds(last_gc_end=None)]
    foreign = backup_task(900, "pve-node-9", ours=False, cluster_id=None)
    busy = plan(maint(snaps, datastores=due_gc, last_prune=lp, tasks=[foreign]))
    assert busy == [Action(kind="start_verify", ds=DS_A, ns="", group="vm/200", outdated_after_days=30, read_threads=2)]
    assert plan(maint(snaps, datastores=due_gc, last_prune=lp)) == [Action(kind="start_gc", ds=DS_A)]
    sync = task("sync", 300, ds_key=DS_B, src=DS_A)
    dss = [ds(last_gc_end=None), ds(DS_B, last_gc_end=RECENT_GC)]
    assert [a.kind for a in plan(maint(snaps, datastores=dss, last_prune=lp, tasks=[sync]))] == ["start_verify"]
    slow = [ds(slow=True, last_gc_end=None)]
    assert plan(maint(snaps, datastores=slow, last_prune=lp, tasks=[foreign])) == []


# --- a group being written ---


def in_progress(start):
    """The unfinished snapshot PBS lists while a backup writes it."""
    return snap(None, time=start)


def test_no_verify_of_a_group_whose_backup_runs():
    old = NOW - timedelta(days=3)
    snaps = {key(100): (unverified(old), in_progress(NOW - timedelta(minutes=5))), key(200): (unverified(old),)}
    actions = plan(maint(snaps, last_prune=pruned_now(snaps), tasks=[backup_task(100)]))
    assert [(a.kind, a.group) for a in actions] == [("start_verify", "vm/200")]
    only = {key(100): snaps[key(100)]}
    assert plan(maint(only, last_prune=pruned_now(only), tasks=[backup_task(100)])) == []


def test_no_verify_of_a_group_whose_backup_is_chosen_in_this_plan():
    g = guest(100)
    snaps = {key(100): (unverified(NOW - timedelta(days=3)),)}
    actions = plan(maint(snaps, guests=[g], last_prune=pruned_now(snaps)))
    assert [(a.kind, a.group) for a in actions] == [("start_backup", "vm/100")]


def test_no_verify_of_a_group_a_pull_writes_into():
    off = (DS_B[0], DS_B[1], "", "vm/100")
    snaps = {off: (unverified(NOW - timedelta(days=3)),)}
    dss = [ds(last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]
    pulling = sync_task(100, upid="UPID:pbs-b:sync")
    assert plan(maint(snaps, datastores=dss, last_prune=pruned_now(snaps), tasks=[pulling])) == []
    # The source group of that pull is not being written: it may be verified.
    src = {key(100): (unverified(NOW - timedelta(days=3)),)}
    actions = plan(maint(src, datastores=dss, last_prune=pruned_now(src), tasks=[pulling]))
    assert [(a.kind, a.ds, a.group) for a in actions] == [("start_verify", DS_A, "vm/100")]


def test_unfinished_snapshot_counts_for_nothing():
    done = vsnap(NOW - timedelta(days=1))
    writing = in_progress(NOW - timedelta(minutes=5))
    snaps = {key(100): (done, writing)}
    last_prune = {key(100): done.time}
    # Neither "needs verification" nor "newer than last prune": with its backup
    # running, and as a stale leftover of a dead backup (no task) alike.
    assert plan(maint(snaps, last_prune=last_prune, tasks=[backup_task(100, "pve-node-9")])) == []
    assert plan(maint(snaps, last_prune=last_prune)) == []
    only = {key(100): (writing,)}
    assert plan(maint(only)) == [], "a group with only an unfinished snapshot is no candidate"
    # A newer finished snapshot is pruned and verified as usual.
    newer = {key(100): (done, unverified(NOW - timedelta(hours=1)), writing)}
    assert [a.kind for a in plan(maint(newer, last_prune=last_prune))] == ["start_verify"]
    held = {("verify", key(100)): NOW + timedelta(hours=1)}
    assert [a.kind for a in plan(maint(newer, last_prune=last_prune, not_before=held))] == ["prune"]


# --- what the executor needs (stage 2) ---

PULL_NS = "offsite"


def pull_store(**kw):
    """DS_B as a datastore a sync writes into (namespace "offsite")."""
    return [ds(last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC, pull_namespaces=(PULL_NS,), **kw)]


def copy_key(vmid):
    return key(vmid, DS_B, PULL_NS)


def verifies(actions):
    return kinds(actions, "start_verify")


def test_verify_on_a_pull_namespace_with_one_open_snapshot_names_it():
    old, new = NOW - timedelta(days=9), NOW - timedelta(days=2)
    snaps = {copy_key(100): (vsnap(old, verified=NOW - timedelta(days=1)), unverified(new))}
    (action,) = verifies(plan(maint(snaps, datastores=pull_store(), last_prune=pruned_now(snaps))))
    assert (action.ds, action.ns, action.group) == (DS_B, PULL_NS, "vm/100")
    assert action.snapshots == (new,)
    assert action.ignore_verified is False  # PBS would skip even a named snapshot carrying the copied mark
    assert action.outdated_after_days is None


def test_verify_on_a_pull_namespace_with_several_open_snapshots_is_one_group_task_not_ignoring_verified():
    times = [NOW - timedelta(days=d) for d in (9, 5, 2)]
    snaps = {copy_key(100): tuple(unverified(t) for t in times)}
    actions = verifies(plan(maint(snaps, datastores=pull_store(), last_prune=pruned_now(snaps))))
    assert actions == [
        Action(
            kind="start_verify",
            ds=DS_B,
            ns=PULL_NS,
            group="vm/100",
            snapshots=(),
            ignore_verified=False,
            read_threads=2,
        )
    ]  # one task for the group: every chunk read once, never one task per snapshot
    # An outdated snapshot counts as open too.
    outdated = {copy_key(100): (vsnap(times[0], verified=NOW - timedelta(days=31)), unverified(times[2]))}
    (action,) = verifies(plan(maint(outdated, datastores=pull_store(), last_prune=pruned_now(outdated))))
    assert (action.snapshots, action.ignore_verified) == ((), False)


def test_verify_on_a_backup_namespace_uses_outdated_after():
    times = [NOW - timedelta(days=d) for d in (9, 5)]
    snaps = {key(100): tuple(unverified(t) for t in times)}
    dss = [ds(last_gc_end=RECENT_GC, recheck_days=21, pull_namespaces=("elsewhere",))]
    (action,) = verifies(plan(maint(snaps, datastores=dss, last_prune=pruned_now(snaps))))
    assert (action.snapshots, action.ignore_verified, action.outdated_after_days) == ((), True, 21)
    assert action.read_threads == 2  # empty: two, slow or not
    # One open snapshot on a backup namespace: still the whole group (PBS skips what is fresh).
    one = {key(100): (unverified(times[0]), vsnap(times[1]))}
    (action,) = verifies(plan(maint(one, datastores=dss, last_prune=pruned_now(one))))
    assert (action.snapshots, action.ignore_verified, action.outdated_after_days) == ((), True, 21)


def test_a_verify_never_reads_with_one_thread():
    snaps = {key(100): (unverified(NOW - timedelta(days=2)),)}
    slow = [ds(slow=True, last_gc_end=RECENT_GC)]
    (action,) = verifies(plan(maint(snaps, datastores=slow, last_prune=pruned_now(snaps))))
    assert action.read_threads == 2
    copies = {copy_key(100): (unverified(NOW - timedelta(days=2)),)}
    (action,) = verifies(plan(maint(copies, datastores=pull_store(slow=True), last_prune=pruned_now(copies))))
    assert (action.read_threads, action.ignore_verified) == (2, False)
    for stored, want in ((1, 2), (2, 2), (6, 6)):  # a stored 1 (before the minimum) is lifted
        dss = [ds(slow=True, last_gc_end=RECENT_GC, verify_read_threads=stored)]
        (action,) = verifies(plan(maint(snaps, datastores=dss, last_prune=pruned_now(snaps))))
        assert action.read_threads == want
    old = [ds(last_gc_end=RECENT_GC, read_threads_known=False)]  # a PBS before 4.1 is sent nothing
    (action,) = verifies(plan(maint(snaps, datastores=old, last_prune=pruned_now(snaps))))
    assert action.read_threads is None


def test_the_datastores_read_threads_go_into_the_verify():
    snaps = {key(100): (unverified(NOW - timedelta(days=2)),)}
    for kw, want in (
        ({"verify_read_threads": 4}, 4),
        ({"verify_read_threads": 4, "slow": True}, 4),  # slow or not
        ({"verify_read_threads": 1}, 2),  # a stored 1 is lifted to the minimum
    ):
        dss = [ds(last_gc_end=RECENT_GC, **kw)]
        (action,) = verifies(plan(maint(snaps, datastores=dss, last_prune=pruned_now(snaps))))
        assert action.read_threads == want, kw


def test_a_pbs_that_does_not_take_read_threads_is_never_sent_any():
    # PBS older than 4.1 (or its version unread): the parameter would be refused, so none goes out,
    # neither the setting nor the minimum.
    snaps = {key(100): (unverified(NOW - timedelta(days=2)),)}
    for kw in ({"verify_read_threads": 4}, {"slow": True}, {"verify_read_threads": 8, "slow": True}):
        dss = [ds(last_gc_end=RECENT_GC, read_threads_known=False, **kw)]
        (action,) = verifies(plan(maint(snaps, datastores=dss, last_prune=pruned_now(snaps))))
        assert action.read_threads is None, kw


def test_prune_carries_the_groups_retention():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),), key(101): (vsnap(NOW - timedelta(hours=1)),)}
    retention = {key(100): {"keep-daily": 30, "keep-monthly": 6}, key(101): {"keep-last": 4}}
    prunes = kinds(plan(maint(snaps, retention=retention)), "prune")
    assert {a.group: a.keep for a in prunes} == {"vm/100": retention[key(100)], "vm/101": retention[key(101)]}


def test_a_group_without_retention_is_not_pruned():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),), key(101): (vsnap(NOW - timedelta(hours=1)),)}
    prunes = kinds(plan(maint(snaps, retention={key(101): {"keep-last": 4}})), "prune")
    assert [a.group for a in prunes] == ["vm/101"]  # no default invented for vm/100
    assert plan(maint(snaps, retention={})) == []


def test_gc_respects_its_back_off():
    due = [ds(last_gc_end=None)]
    held = {("gc", (*DS_A, "", "")): NOW + timedelta(minutes=30)}
    assert plan(maint(datastores=due, not_before=held)) == []
    passed = {("gc", (*DS_A, "", "")): NOW}
    assert plan(maint(datastores=due, not_before=passed)) == [Action(kind="start_gc", ds=DS_A)]
    # A GC held back does not hold verifying back either.
    snaps = {key(200): (unverified(NOW - timedelta(days=2)),)}
    actions = plan(maint(snaps, datastores=due, last_prune=pruned_now(snaps), not_before=held))
    assert [a.kind for a in actions] == ["start_verify"]


def failed(time, failed_at):
    """A snapshot whose last verification (here) failed at `failed_at`."""
    return replace(unverified(time), verify_failed_at=failed_at)


def test_a_failed_verification_waits_seven_days():
    from app.services.conductor.planner import VERIFY_FAILED_RETRY_DAYS

    assert VERIFY_FAILED_RETRY_DAYS == 7
    bad, failed_at = NOW - timedelta(days=3), NOW - timedelta(days=2)
    snaps = {key(100): (vsnap(NOW - timedelta(days=9)), failed(bad, failed_at))}

    def at(now):
        return verifies(plan(replace(maint(snaps, last_prune=pruned_now(snaps)), now=now)))

    assert at(NOW) == [], "the known-bad snapshot is not verified again the next day"
    assert at(failed_at + timedelta(days=7) - timedelta(minutes=1)) == []
    # After the wait it is open; PBS counts a failed state as verified under its filter: named, filter off.
    (action,) = at(failed_at + timedelta(days=7))
    assert (action.group, action.snapshots, action.ignore_verified) == ("vm/100", (bad,), False)
    assert action.outdated_after_days is None


def test_a_recently_failed_snapshot_does_not_hold_the_others_back():
    bad, new = NOW - timedelta(days=3), NOW - timedelta(days=1)
    snaps = {key(100): (failed(bad, NOW - timedelta(days=2)), unverified(new))}
    (action,) = verifies(plan(maint(snaps, last_prune=pruned_now(snaps))))
    # Backup namespace, the failure is recent: the filter (which skips it) does the work.
    assert (action.snapshots, action.ignore_verified, action.outdated_after_days) == ((), True, 30)


def test_an_old_failure_with_other_open_snapshots_is_one_group_task_without_the_filter():
    bad, new = NOW - timedelta(days=12), NOW - timedelta(days=1)
    snaps = {key(100): (failed(bad, NOW - timedelta(days=10)), unverified(new))}
    (action,) = verifies(plan(maint(snaps, last_prune=pruned_now(snaps))))
    assert (action.snapshots, action.ignore_verified, action.outdated_after_days) == ((), False, None)


def test_on_a_pull_namespace_a_recent_failure_is_not_open():
    bad, new = NOW - timedelta(days=4), NOW - timedelta(days=1)
    copies = {copy_key(100): (failed(bad, NOW - timedelta(days=2)), unverified(new))}
    (action,) = verifies(plan(maint(copies, datastores=pull_store(), last_prune=pruned_now(copies))))
    assert (action.snapshots, action.ignore_verified) == ((new,), False)
    only_bad = {copy_key(100): (failed(bad, NOW - timedelta(days=2)),)}
    assert verifies(plan(maint(only_bad, datastores=pull_store(), last_prune=pruned_now(only_bad)))) == []


def test_an_empty_retention_is_not_pruned():
    snaps = {key(100): (vsnap(NOW - timedelta(hours=1)),)}
    assert plan(maint(snaps, retention={key(100): {}})) == []


NIGHT = replace(cluster(), night_end=NOW + timedelta(hours=8))
TO_VERIFY = {key(200): (unverified(NOW - timedelta(days=1)),)}
SLOW = [ds(slow=True, last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]
# pve-node-1 backs a guest up to DS_B: guest 100 (due, to the slow DS_A) waits this minute
NODE_BUSY = backup_task(900, "pve-node-1", ds_key=DS_B)


def night_verifies(*, ended_ago=timedelta(minutes=10), guests=None, clusters=None, datastores=None, tasks=None,
                   **kw):  # fmt: skip
    """The verifies planned on DS_A in the backup night: guest 101's backup into it ended `ended_ago`."""
    snaps = {**TO_VERIFY, key(101): (snap(NOW - ended_ago),)}
    state_ = maint(snaps, guests=[guest(100), guest(101)] if guests is None else guests,
                   datastores=datastores or SLOW, clusters=clusters or [NIGHT],
                   tasks=[NODE_BUSY] if tasks is None else tasks, last_prune=pruned_now(snaps), **kw)  # fmt: skip
    return [a.group for a in plan(state_) if a.kind == "start_verify" and a.ds == DS_A]


def test_no_new_verify_while_the_nights_backups_flow_there():
    """The verifies of a backup day start after the night's backups - on a slow and on a fast datastore."""
    assert night_verifies() == []
    assert night_verifies(datastores=[ds(last_gc_end=RECENT_GC), ds(DS_B, last_gc_end=RECENT_GC)]) == []


def test_the_slow_store_verify_rule_needs_backups_flowing_into_it():
    assert night_verifies(ended_ago=timedelta(minutes=19)) == []
    assert night_verifies(ended_ago=timedelta(minutes=21)) == ["vm/200"]  # nothing flowing: no starvation


def test_the_slow_store_verify_rule_ends_with_the_nights_due_guests_or_its_window():
    done = {"guests": [guest(101)]}  # the guests of DS_A are through
    assert night_verifies(**done) == ["vm/200"]
    assert night_verifies(clusters=[replace(cluster(), night_end=NOW - timedelta(minutes=1))]) == ["vm/200"]
    assert night_verifies(clusters=[cluster()]) == ["vm/200"]  # no night window: never this rule
    paused = replace(NIGHT, pause_until=NOW + timedelta(hours=1))
    assert night_verifies(clusters=[paused]) == ["vm/200"]


def test_a_guest_that_cannot_start_does_not_hold_the_slow_store_verifies():
    assert night_verifies(nodes=[node(online=False)]) == ["vm/200"]
    assert night_verifies(nodes=[node(maintenance_until=NOW + timedelta(hours=1))]) == ["vm/200"]
    retry = [guest(100, attempts=1), guest(101)]
    gap = {("backup", key(100)): NOW + timedelta(minutes=10)}
    assert night_verifies(guests=retry, not_before=gap) == ["vm/200"]
    assert night_verifies(open_backup_groups=frozenset({key(100)})) == ["vm/200"]
    assert night_verifies(guests=[guest(100, needs_attention=True), guest(101)]) == ["vm/200"]


def test_a_running_own_verify_on_a_slow_store_is_not_aborted_for_a_backup():
    ours = task("verify", 200, upid="UPID:ours")
    snaps = {**TO_VERIFY}
    actions = plan(maint(snaps, guests=[guest(100)], datastores=SLOW, clusters=[NIGHT], tasks=[ours],
                         last_prune=pruned_now(snaps)))  # fmt: skip
    assert [a.kind for a in actions] == ["start_backup"]


# --- the verify cadence: every N days, planned anew every cycle ---

EVERY5 = [ds(last_gc_end=RECENT_GC, verify_every_days=5)]


def cadence_verifies(snaps, **kw):
    return [a.group for a in plan(maint(snaps, datastores=EVERY5, last_prune=pruned_now(snaps), **kw))]


def test_a_group_is_verified_every_n_days_not_after_every_backup():
    fresh = {key(100): (vsnap(NOW - timedelta(days=2), verified=NOW - timedelta(days=1)), unverified(DONE_TODAY))}
    assert cadence_verifies(fresh) == []  # verified a day ago: the new snapshot waits for the group's turn
    due = {key(100): (vsnap(NOW - timedelta(days=6), verified=NOW - timedelta(days=5)),
                      unverified(NOW - timedelta(days=3)), unverified(DONE_TODAY))}  # fmt: skip
    assert cadence_verifies(due) == ["vm/100"]  # one task for the snapshots written since
    nearly = {key(100): (vsnap(NOW - timedelta(days=6), verified=NOW - timedelta(days=4, hours=13)),
                         unverified(DONE_TODAY))}  # fmt: skip
    assert cadence_verifies(nearly) == ["vm/100"]  # the slack: the turn does not drift later every round
    assert cadence_verifies({key(100): (unverified(DONE_TODAY),)}) == ["vm/100"]  # never verified here: at once


def test_a_failed_group_with_a_newer_unverified_backup_does_not_wait_for_its_turn():
    # The failed verify itself verified older snapshots OK a day ago: by the cadence the turn is days away.
    ok_old = vsnap(NOW - timedelta(days=4), verified=NOW - timedelta(days=1))
    bad = replace(unverified(NOW - timedelta(days=2)), verify_failed_at=NOW - timedelta(days=1))
    assert cadence_verifies({key(100): (ok_old, bad)}) == []  # nothing newer: a verify would fail again
    assert cadence_verifies({key(100): (ok_old, bad, unverified(DONE_TODAY))}) == ["vm/100"]
    # a newer one verified already: the failure is cured, the cadence applies
    cured = vsnap(DONE_TODAY - timedelta(days=1), verified=NOW - timedelta(hours=20))
    assert cadence_verifies({key(100): (ok_old, bad, cured, unverified(DONE_TODAY))}) == []


def test_the_days_first_verify_is_the_longest_then_only_what_fits_before_the_next_night():
    guests = [guest(100)]
    done = snap(DONE_TODAY)  # tonight's backup of the guest is through
    old = NOW - timedelta(days=9)
    snaps = {
        key(100): (vsnap(old, verified=old), done),
        key(200): (unverified(old),),
        key(300): (unverified(old),),
    }
    left_s = int((DAY_START + timedelta(days=1) - NOW).total_seconds())
    est = {key(200): left_s + 7200, key(300): 600, key(100): left_s + 3600}
    # nothing verified since the backup day began: the longest goes first although it cannot end before the night
    assert cadence_verifies(snaps, guests=guests, verify_est_s=est) == ["vm/200"]
    started_today = {DS_A: DAY_START + timedelta(minutes=45)}
    # the day's first verify ran already: only a group that ends before the next backup day starts
    assert cadence_verifies(snaps, guests=guests, verify_est_s=est, last_verify_start=started_today) == ["vm/300"]
    too_long = {key(200): left_s + 7200, key(300): left_s + 60, key(100): left_s + 3600}
    assert cadence_verifies(snaps, guests=guests, verify_est_s=too_long, last_verify_start=started_today) == []
    # one that fits no day at all runs whenever it is due
    never = {key(200): 25 * 3600, key(300): left_s + 60, key(100): left_s + 3600}
    assert cadence_verifies(snaps, guests=guests, verify_est_s=never, last_verify_start=started_today) == ["vm/200"]
    # a group with an open failure does not wait a day for the "longest first" place
    bad = replace(unverified(old), verify_failed_at=NOW - timedelta(days=2))
    failed = {**snaps, key(200): (bad, unverified(NOW - timedelta(days=1)))}
    assert cadence_verifies(failed, guests=guests, verify_est_s=too_long, last_verify_start=started_today) == ["vm/200"]


def test_a_gone_guest_does_not_hold_the_slow_store_verifies():
    """L6: a guest gone from PVE is never due - it holds nothing back either."""
    assert night_verifies(guests=[replace(guest(100), gone=True), guest(101)]) == ["vm/200"]


def test_after_an_abort_for_a_backup_tonight_the_slow_store_holds_new_verifies_without_flow():
    """L6: once an own verify was aborted for a backup this night and a guest is still due there, no new verify
    starts on the slow datastore for the rest of the night - also when no backup flowed for a while."""
    tonight = {DS_A: NOW - timedelta(minutes=50)}
    assert night_verifies(ended_ago=timedelta(minutes=40), verify_aborted_for_backup=tonight) == []
    last_night = {DS_A: DAY_START - timedelta(hours=2)}
    assert night_verifies(ended_ago=timedelta(minutes=40), verify_aborted_for_backup=last_night) == ["vm/200"]
    done = [guest(101)]  # nobody due any more: the verifies run
    assert night_verifies(guests=done, verify_aborted_for_backup=tonight) == ["vm/200"]


def test_the_observer_reads_the_abort_for_a_backup_from_the_own_tasks():
    from app.services.conductor import observer

    rows = [
        {"kind": "verify", "detail": "aborted: backup_due: OK", "pbs_host": "pbs-a", "store": "store-a",
         "started_at": NOW - timedelta(hours=2), "ended_at": NOW - timedelta(hours=1)},
        {"kind": "verify", "detail": "aborted on stop", "pbs_host": "pbs-a", "store": "store-a",
         "started_at": NOW, "ended_at": NOW},
        {"kind": "verify", "detail": "aborted: backup_due", "pbs_host": "pbs-b", "store": "store-b",
         "started_at": NOW - timedelta(minutes=5), "ended_at": None},
    ]  # fmt: skip
    assert observer.verify_aborted_for_backup(rows) == {
        DS_A: NOW - timedelta(hours=1),
        DS_B: NOW - timedelta(minutes=5),
    }


# --- a failed own verify is not repeated while its group has not changed (pure) ---


def test_a_group_whose_last_verify_failed_unchanged_is_not_verified_the_next_one_is():
    snaps = {key(100): (unverified(NOW - timedelta(days=3)),), key(200): (unverified(NOW - timedelta(days=2)),)}
    st = maint(snaps, last_prune=pruned_now(snaps), verify_unchanged=frozenset({key(100)}))
    assert [(a.kind, a.group) for a in plan(st)] == [("start_verify", "vm/200")]
    only = {key(100): snaps[key(100)]}
    assert not kinds(
        plan(maint(only, last_prune=pruned_now(only), verify_unchanged=frozenset({key(100)}))), "start_verify"
    )


def _failed_verify(started_at, ended_at, times, *, ok=False, upid="UPID:x", group="vm/100"):
    """An own-task row of a verify as the database returns it."""
    return {"kind": "verify", "pbs_host": DS_A[0], "store": DS_A[1], "ns": "", "grp": group, "upid": upid,
            "started_at": started_at, "ended_at": ended_at, "ok": ok,
            "group_snapshots": [int(t.timestamp()) for t in times]}  # fmt: skip


def test_failed_verify_unchanged_until_a_snapshot_comes_or_goes_or_is_verified_after_it():
    from app.services.conductor.observer import failed_verify_unchanged

    old, older = NOW - timedelta(days=3), NOW - timedelta(days=4)
    start, end = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
    row = _failed_verify(start, end, [older, old])
    listed = {key(100): (unverified(older), unverified(old))}
    assert failed_verify_unchanged([row], listed) == {key(100)}
    # a new snapshot since the verify started
    assert (
        failed_verify_unchanged([row], {key(100): (*listed[key(100)], unverified(NOW - timedelta(hours=1)))}) == set()
    )
    # a snapshot listed then is gone
    assert failed_verify_unchanged([row], {key(100): (unverified(old),)}) == set()
    # a backup that ran while the verify ended was listed right after it; finished, it is a new snapshot
    running = NOW - timedelta(hours=2, minutes=30)
    during = _failed_verify(start, end, [older, old, running])
    in_progress = replace(unverified(running), ended=None)
    assert failed_verify_unchanged([during], {key(100): (*listed[key(100)], in_progress)}) == {key(100)}
    assert failed_verify_unchanged([during], {key(100): (*listed[key(100)], unverified(running))}) == set()
    # someone verified one after it ended (ok or failed)
    assert (
        failed_verify_unchanged([row], {key(100): (vsnap(older, verified=end + timedelta(hours=1)), unverified(old))})
        == set()
    )
    failed_later = replace(unverified(old), verify_failed_at=end + timedelta(minutes=30))
    assert failed_verify_unchanged([row], {key(100): (unverified(older), failed_later)}) == set()
    # its own marks (a snapshot it verified OK, the one it flagged) are no change
    own_marks = (vsnap(older, verified=end), replace(unverified(old), verify_failed_at=end))
    assert failed_verify_unchanged([row], {key(100): own_marks}) == {key(100)}
    # a stale listing that still shows a snapshot pruned before the verify: no new snapshot
    stale = (unverified(NOW - timedelta(days=9)), *listed[key(100)])
    assert failed_verify_unchanged([row], {key(100): stale}) == {key(100)}


def test_failed_verify_unchanged_takes_the_last_own_verify_with_a_result():
    from app.services.conductor.observer import failed_verify_unchanged

    old = NOW - timedelta(days=3)
    listed = {key(100): (unverified(old),)}
    first = _failed_verify(NOW - timedelta(hours=5), NOW - timedelta(hours=4), [old], upid="UPID:a")
    later_ok = _failed_verify(NOW - timedelta(hours=3), NOW - timedelta(hours=2), [old], ok=True, upid="UPID:b")
    aborted = _failed_verify(NOW - timedelta(hours=1), NOW - timedelta(minutes=30), [old], ok=None, upid="UPID:c")
    assert failed_verify_unchanged([first, later_ok], listed) == set()  # it succeeded since
    assert failed_verify_unchanged([first, aborted], listed) == {key(100)}  # an abort has no result
    unknown = {**first, "group_snapshots": None}  # the listing could not be read after it: the back-off alone
    assert failed_verify_unchanged([unknown], listed) == set()
    never_ran = {**first, "upid": ""}  # a refused start never ran on PBS
    assert failed_verify_unchanged([never_ran], listed) == set()
    running = {**first, "ended_at": None}
    assert failed_verify_unchanged([running], listed) == set()
