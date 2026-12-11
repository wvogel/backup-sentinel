"""Offsite sync rules of the conductor planner (pure)."""

import copy
from dataclasses import replace
from datetime import timedelta

from conductor_factories import (
    CYCLE_START,
    DAY_START,
    DS_A,
    DS_B,
    NOW,
    backup_task,
    cluster,
    ds,
    guest,
    kinds,
    route,
    started,
    state,
    sync_task,
    task,
    vsnap,
)

from app.services.conductor.model import Action, Snap
from app.services.conductor.planner import plan

DS_C = ("pbs-c", "store-c")
RECENT_GC = NOW - timedelta(days=1)
DONE_TODAY = DAY_START + timedelta(minutes=30)  # the backup of today ended: not due


def sguest(vmid, node="pve-node-1", *, src=DS_A, dst=DS_B, route_id=1, cluster_id=1):
    return guest(vmid, node, ds=src, offsite=dst, route_id=route_id, cluster_id=cluster_id)


def pullable(g, *, verified=NOW - timedelta(days=1), encrypted=True):
    """Snapshots of the guest's source group: an older verified one, today's not yet verified."""
    return {
        g.target: (
            vsnap(DONE_TODAY - timedelta(days=1), verified=verified, encrypted=encrypted),
            vsnap(DONE_TODAY, verified=None),
        )
    }


def sstate(guests, *, routes=None, datastores=None, snaps=None, **kw):
    snaps = snaps if snaps is not None else {k: v for g in guests for k, v in pullable(g).items()}
    return state(
        list(guests),
        datastores=datastores or [ds(DS_A, mode="off"), ds(DS_B, mode="off"), ds(DS_C, mode="off")],
        snaps=snaps,
        routes=tuple(routes or (route(),)),
        **kw,
    )


def syncs(actions):
    return [a.group for a in kinds(actions, "start_sync")]


def test_sync_starts_with_action_shape():
    g = sguest(100)
    assert plan(sstate([g])) == [
        Action(
            kind="start_sync",
            ds=DS_B,
            ns="",
            group="vm/100",
            cluster_id=1,
            route_id=1,
            src=DS_A,
            reason="unknown_estimate",
        )
    ]


def test_sync_target_namespace_from_offsite_key():
    g = guest(100, ds=DS_A, offsite=DS_B, offsite_ns="offsite", route_id=1)
    [a] = plan(sstate([g], routes=[route(dst_ns="offsite")]))
    assert (a.ds, a.ns, a.group) == (DS_B, "offsite", "vm/100")


def test_not_outside_window():
    g = sguest(100)
    assert plan(sstate([g], routes=[route(window_open=False)])) == []
    assert plan(sstate([g], routes=[route(window_end=NOW)])) == []
    assert syncs(plan(sstate([g], routes=[route(window_end=NOW + timedelta(seconds=1))]))) == ["vm/100"]


def test_one_pull_per_direction_per_pbs():
    # Two routes into pbs-b: one start.
    a = sguest(100, "pve-node-1", src=DS_A, route_id=1)
    c = sguest(101, "pve-node-2", src=DS_C, route_id=2)
    into_b = sstate([a, c], routes=[route(1, src=DS_A), route(2, src=DS_C)])
    assert len(syncs(plan(into_b))) == 1
    # A pull a->b and one b->a share the line in opposite directions: both start.
    back = sguest(200, "pve-node-2", src=DS_B, dst=DS_A, route_id=2)
    both = sstate([a, back], routes=[route(1, src=DS_A, dst=DS_B), route(2, src=DS_B, dst=DS_A)])
    assert sorted(syncs(plan(both))) == ["vm/100", "vm/200"]
    # The limit is a setting per PBS.
    assert (
        len(syncs(plan(sstate([a, c], routes=[route(1), route(2, src=DS_C)], pulls_per_direction={"pbs-b": 2})))) == 2
    )


def test_the_limit_per_link_shares_a_target_between_two_sources():
    a1, a2 = sguest(100, "pve-node-1", src=DS_A, route_id=1), sguest(101, "pve-node-1", src=DS_A, route_id=1)
    c = sguest(102, "pve-node-2", src=DS_C, route_id=2)
    routes = [route(1, src=DS_A), route(2, src=DS_C)]
    wide = {"pbs-a": 4, "pbs-b": 2, "pbs-c": 4}
    # Without a limit per link the first source takes both places of the target.
    assert sorted(syncs(plan(sstate([a1, a2, c], routes=routes, pulls_per_direction=wide)))) == ["vm/100", "vm/101"]
    # One per link: one pull from each source.
    shared = sstate([a1, a2, c], routes=routes, pulls_per_direction=wide, pulls_per_link={"pbs-b": 1})
    assert sorted(syncs(plan(shared))) == ["vm/100", "vm/102"]
    # The limit per PBS still holds beside it.
    tight = sstate([a1, a2, c], routes=routes, pulls_per_direction=wide | {"pbs-b": 1}, pulls_per_link={"pbs-b": 2})
    assert len(syncs(plan(tight))) == 1
    # A pull already running on the link counts.
    busy = sstate([a2, c], routes=routes, tasks=[sync_task(100)], pulls_per_direction=wide, pulls_per_link={"pbs-b": 1})
    assert syncs(plan(busy)) == ["vm/102"]


def test_two_pulls_out_of_one_pbs_also_limited():
    a = sguest(100, "pve-node-1", dst=DS_B, route_id=1)
    c = sguest(101, "pve-node-2", dst=DS_C, route_id=2)
    st = sstate([a, c], routes=[route(1, dst=DS_B), route(2, dst=DS_C)])
    assert len(syncs(plan(st))) == 1
    st2 = sstate([a, c], routes=[route(1, dst=DS_B), route(2, dst=DS_C)], pulls_per_direction={"pbs-a": 2})
    assert len(syncs(plan(st2))) == 2


def test_running_foreign_pull_counts_against_the_line():
    g = sguest(100)
    foreign = sync_task(900, src=DS_C, dst=DS_B, ours=False)
    assert plan(sstate([g], tasks=[foreign])) == []
    out_of_a = sync_task(901, src=DS_A, dst=DS_C, ours=False)
    assert plan(sstate([g], tasks=[out_of_a])) == []


def test_shortest_first():
    a = sguest(100, "pve-node-1")
    b = sguest(101, "pve-node-2")
    st = sstate([a, b], sync_est_s={a.offsite: 3600, b.offsite: 600})
    assert syncs(plan(st)) == ["vm/101"]
    tie = sstate([a, b], sync_est_s={a.offsite: 600, b.offsite: 600})
    assert syncs(plan(tie)) == ["vm/100"]  # ties by offsite group key


def test_oldest_offsite_copy_first_before_the_shortest():
    a = sguest(100, "pve-node-1")
    b = sguest(101, "pve-node-2")
    c = sguest(102, "pve-node-3")
    snaps = {k: v for g in (a, b, c) for k, v in pullable(g).items()}
    snaps[a.offsite] = (vsnap(NOW - timedelta(days=8)),)  # the oldest copy, the longest pull
    snaps[b.offsite] = (vsnap(NOW - timedelta(days=2)),)
    est = {a.offsite: 7200, b.offsite: 600, c.offsite: 3600}
    assert syncs(plan(sstate([a, b, c], snaps=snaps, sync_est_s=est))) == ["vm/102"]  # no copy yet: before all
    assert syncs(plan(sstate([a, b], snaps=snaps, sync_est_s=est))) == ["vm/100"]
    # copies of one day: the shortest first
    snaps[b.offsite] = (vsnap(NOW - timedelta(days=8, minutes=5)),)
    assert syncs(plan(sstate([a, b], snaps=snaps, sync_est_s=est))) == ["vm/101"]


def test_does_not_start_what_cannot_fit():
    g = sguest(100)
    left = 10 * 3600  # route() window ends in 10 h
    assert plan(sstate([g], sync_est_s={g.offsite: left + 1})) == []
    assert syncs(plan(sstate([g], sync_est_s={g.offsite: left}))) == ["vm/100"]


def test_does_not_fit_lets_the_next_one_go():
    big = sguest(100, "pve-node-1")
    small = sguest(101, "pve-node-2")
    st = sstate([big, small], sync_est_s={big.offsite: 20 * 3600, small.offsite: 30 * 3600}, routes=[route()])
    assert plan(st) == []
    st = sstate([big, small], sync_est_s={big.offsite: 20 * 3600}, routes=[route()])
    assert syncs(plan(st)) == ["vm/101"]  # the unknown one starts, the known too-long one does not


def test_unknown_estimate_starts():
    g = sguest(100)
    assert syncs(plan(sstate([g]))) == ["vm/100"]
    known = sguest(101, "pve-node-2")
    st = sstate([g, known], sync_est_s={known.offsite: 9 * 3600})
    assert syncs(plan(st)) == ["vm/101"]  # unknown sorts after the known ones


def test_abort_at_window_end():
    running = sync_task(100, upid="UPID:pbs-b:sync", ns="")
    closed = sstate([], routes=[route(window_open=False)], tasks=[running])
    assert plan(closed) == [
        Action(kind="abort", ds=DS_B, ns="", group="vm/100", upid="UPID:pbs-b:sync", reason="window_end")
    ]
    ended = sstate([], routes=[route(window_end=NOW)], tasks=[running])
    assert kinds(plan(ended), "abort")
    assert plan(sstate([], routes=[route()], tasks=[running])) == []  # window still open


def test_window_abort_only_for_ours_and_matching_route():
    foreign = sync_task(100, upid="UPID:foreign", ours=False)
    assert plan(sstate([], routes=[route(window_open=False)], tasks=[foreign])) == []
    other_route = sync_task(100, src=DS_C, dst=DS_B, upid="UPID:other")
    assert plan(sstate([], routes=[route(window_open=False, src=DS_A)], tasks=[other_route])) == []


def test_window_abort_ignores_stop_and_pause():
    running = sync_task(100, upid="UPID:s")
    st = sstate([], routes=[route(window_open=False)], tasks=[running], global_stopped=True)
    assert [a.reason for a in plan(st)] == ["window_end"]
    open_but_stopped = sstate([], tasks=[running], clusters=[cluster(stopped=True)], global_stopped=True)
    assert plan(open_but_stopped) == []


def test_due_once_per_cycle():
    g = sguest(100)
    assert plan(sstate([g], last_sync={g.offsite: CYCLE_START})) == []
    assert plan(sstate([g], last_sync={g.offsite: CYCLE_START + timedelta(hours=1)})) == []
    assert syncs(plan(sstate([g], last_sync={g.offsite: CYCLE_START - timedelta(seconds=1)}))) == ["vm/100"]


def test_running_pull_of_group_is_not_doubled():
    g = sguest(100)
    assert plan(sstate([g], tasks=[sync_task(100)], pulls_per_direction={"pbs-a": 2, "pbs-b": 2})) == []


def test_no_verified_encrypted_snapshot_no_sync():
    g = sguest(100)
    assert plan(sstate([g], snaps=pullable(g, verified=None))) == []
    assert plan(sstate([g], snaps=pullable(g, encrypted=False))) == []
    assert syncs(plan(sstate([g], snaps={}))) == []  # (its backup is due; no pull)


def test_sync_needs_guest_route_and_offsite():
    no_route = guest(100, offsite=DS_B, route_id=None)
    no_offsite = guest(101, "pve-node-2", route_id=1)
    missing_route = sguest(102, "pve-node-3", route_id=9)
    assert plan(sstate([no_route, no_offsite, missing_route])) == []


def test_sync_gating_by_cluster_global_datastores_and_pbs():
    g = sguest(100)
    soon = NOW + timedelta(hours=1)
    for blocked in (
        sstate([g], clusters=[cluster(mode="off")]),
        sstate([g], clusters=[cluster(pause_until=soon)]),
        sstate([g], clusters=[cluster(stopped=True)]),
        sstate([g], global_stopped=True),
        sstate([g], global_pause_until=soon),
        sstate([g], datastores=[ds(DS_A, mode="off"), ds(DS_B, known=False)]),
        sstate([g], datastores=[ds(DS_A, known=False), ds(DS_B, mode="off")]),
        sstate([g], datastores=[ds(DS_A, mode="off")]),  # target datastore not in the state
        sstate([g], pbs_maintenance={"pbs-a": soon}),
        sstate([g], pbs_maintenance={"pbs-b": soon}),
    ):
        assert plan(blocked) == []
    assert plan(sstate([g], clusters=[cluster(mode="dry_run")])) == plan(sstate([g]))


def test_sync_starts_during_gc_even_on_slow_store():
    g = sguest(100)
    slow = [ds(DS_A, slow=True, mode="off"), ds(DS_B, slow=True, mode="off")]
    gcs = [task("gc", ds_key=DS_A), task("gc", ds_key=DS_B)]
    assert syncs(plan(sstate([g], datastores=slow, tasks=gcs))) == ["vm/100"]


def test_slow_store_sync_not_started_while_backup_runs():
    g = sguest(100)
    slow_src = [ds(DS_A, slow=True, mode="off"), ds(DS_B, mode="off")]
    slow_dst = [ds(DS_A, mode="off"), ds(DS_B, slow=True, mode="off")]
    on_a = backup_task(900, "pve-node-9", ds_key=DS_A, cluster_id=2)
    on_b = backup_task(901, "pve-node-9", ds_key=DS_B, cluster_id=2)
    assert plan(sstate([g], datastores=slow_src, tasks=[on_a])) == []
    assert plan(sstate([g], datastores=slow_dst, tasks=[on_b])) == []
    fast = [ds(DS_A, mode="off"), ds(DS_B, mode="off")]
    assert syncs(plan(sstate([g], datastores=fast, tasks=[on_a, on_b]))) == ["vm/100"]


def test_beside_a_verify_on_a_slow_store_exactly_one_pull_runs():
    # A verify of a large group runs for days: the pulls must not wait for it, but only one goes beside it.
    a, b = sguest(100), sguest(101)
    many = {"pbs-a": 4, "pbs-b": 4}
    for slow_end, verify_on in ((DS_A, DS_A), (DS_B, DS_B)):
        stores = [ds(d, slow=d == slow_end, mode="off") for d in (DS_A, DS_B)]
        verify = task("verify", 300, ds_key=verify_on)
        s = sstate([a, b], datastores=stores, tasks=[verify], pulls_per_direction=many)
        assert syncs(plan(s)) == ["vm/100"]  # one, not both
        running = sync_task(100)
        s = sstate([a, b], datastores=stores, tasks=[verify, running], pulls_per_direction=many)
        assert syncs(plan(s)) == []  # that one runs: no second beside the verify
        s = sstate([a, b], datastores=stores, tasks=[running], pulls_per_direction=many)
        assert syncs(plan(s)) == ["vm/101"]  # without a verify the line's limit alone counts
    # a slow target: never into the very group the verify reads
    stores = [ds(DS_A, mode="off"), ds(DS_B, slow=True, mode="off")]
    s = sstate([a, b], datastores=stores, tasks=[task("verify", 100, ds_key=DS_B)], pulls_per_direction=many)
    assert syncs(plan(s)) == ["vm/101"]


def test_slow_store_sync_waits_for_backup_chosen_in_this_plan():
    g = sguest(100)
    due = guest(101, "pve-node-2", ds=DS_A)
    slow_src = [ds(DS_A, slow=True, mode="off"), ds(DS_B, mode="off")]
    actions = plan(sstate([g, due], datastores=slow_src, snaps=pullable(g)))
    assert started(actions) == [("pve-node-2", "vm/101")] and not kinds(actions, "start_sync")


def test_backup_starts_alongside_running_sync_on_slow_store():
    due = guest(101, "pve-node-2", ds=DS_A)
    slow = [ds(DS_A, slow=True, mode="off"), ds(DS_B, slow=True, mode="off")]
    running = sync_task(100, upid="UPID:s")
    actions = plan(sstate([due], datastores=slow, tasks=[running], snaps={}))
    assert [a.kind for a in actions] == ["start_backup"]  # no abort of the running sync


def test_chosen_sync_holds_gc_and_beside_one_pull_a_verify_runs_on_slow_store():
    g = sguest(100)
    src = g.target
    snaps = {src: (vsnap(DONE_TODAY - timedelta(days=1)), vsnap(DONE_TODAY, verified=None))}
    slow = [ds(DS_A, slow=True, last_gc_end=None), ds(DS_B, mode="off")]
    actions = plan(sstate([g], datastores=slow, snaps=snaps, last_prune={src: DONE_TODAY}))
    assert [a.kind for a in actions] == ["start_sync", "start_verify"]  # one pull and a verify side by side
    two = sstate([g], datastores=slow, snaps=snaps, last_prune={src: DONE_TODAY}, tasks=[sync_task(300)])
    two = replace(two, pulls_per_direction={"pbs-a": 4, "pbs-b": 4})
    assert [a.kind for a in plan(two)] == ["start_sync"]  # two pulls read the slow store: no verify beside them
    fast = [ds(DS_A, last_gc_end=None), ds(DS_B, mode="off")]
    actions = plan(sstate([g], datastores=fast, snaps=snaps, last_prune={src: DONE_TODAY}))
    assert [a.kind for a in actions] == ["start_sync", "start_verify"]  # sync is heavy: no GC, verify goes on
    fast_gc_done = [ds(DS_A, last_gc_end=RECENT_GC), ds(DS_B, mode="off")]
    actions = plan(sstate([g], datastores=fast_gc_done, snaps=snaps, last_prune={src: DONE_TODAY}))
    assert [a.kind for a in actions] == ["start_sync", "start_verify"]


def test_deterministic_and_inputs_not_mutated():
    guests = [sguest(100 + i, f"pve-node-{i}", route_id=1 + i % 2, src=DS_A if i % 2 == 0 else DS_C) for i in range(6)]
    st = sstate(
        guests,
        routes=[route(1, src=DS_A), route(2, src=DS_C)],
        sync_est_s={g.offsite: 60 * (i % 3) + 60 for i, g in enumerate(guests)},
        pulls_per_direction={"pbs-b": 2},
        tasks=[sync_task(900, src=DS_C, dst=DS_B, upid="UPID:x")],
        last_sync={guests[0].offsite: CYCLE_START - timedelta(days=7)},
    )
    before = copy.deepcopy(st)
    first, second = plan(st), plan(st)
    assert first == second and len(first) == len(set(first))
    assert st == before


# --- pulls longer than a window, open-ended windows ---


def test_too_long_for_tonight_waits_for_a_longer_window():
    g = sguest(100)
    est = {g.offsite: 20 * 3600}  # 10 h left tonight
    assert plan(sstate([g], sync_est_s=est, routes=[route(longest_window_s=61 * 3600)])) == []
    assert plan(sstate([g], sync_est_s=est, routes=[route(longest_window_s=20 * 3600)])) == []  # fits exactly
    assert plan(sstate([g], sync_est_s=est, routes=[route(longest_window_s=None)])) == []  # unknown: could fit


def test_longer_than_any_window_starts_with_warning_reason():
    g = sguest(100)
    st = sstate([g], sync_est_s={g.offsite: 70 * 3600}, routes=[route(longest_window_s=61 * 3600)])
    assert plan(st) == [
        Action(
            kind="start_sync",
            ds=DS_B,
            ns="",
            group="vm/100",
            cluster_id=1,
            route_id=1,
            src=DS_A,
            reason="too_long_for_any_window",
        )
    ]


def test_unknown_estimate_warns_fitting_pull_carries_no_reason():
    g = sguest(100)
    assert [a.reason for a in plan(sstate([g], routes=[route(longest_window_s=61 * 3600)]))] == ["unknown_estimate"]
    fits = sstate([g], sync_est_s={g.offsite: 3600}, routes=[route(longest_window_s=61 * 3600)])
    assert [a.reason for a in plan(fits)] == [""]


def test_open_window_with_unknown_end_starts_and_never_aborts():
    g = sguest(100)
    open_ended = route(window_end=None)
    long = {g.offsite: 100 * 3600}
    assert syncs(plan(sstate([g], routes=[open_ended], sync_est_s=long))) == ["vm/100"]  # no fit check
    running = sync_task(100, upid="UPID:s")
    assert plan(sstate([], routes=[open_ended], tasks=[running])) == []
    closed = route(window_open=False, window_end=None)
    assert kinds(plan(sstate([], routes=[closed], tasks=[running])), "abort")


# --- fix round: back-off, route matching, shared offsite group ---


def test_sync_held_back_lets_the_next_pull_take_the_line():
    a = sguest(100, "pve-node-1")
    b = sguest(101, "pve-node-2")
    est = {a.offsite: 600, b.offsite: 3600}
    held = {("sync", a.offsite): NOW + timedelta(hours=1)}
    assert syncs(plan(sstate([a, b], sync_est_s=est, not_before=held))) == ["vm/101"]
    past = {("sync", a.offsite): NOW - timedelta(seconds=1)}
    assert syncs(plan(sstate([a, b], sync_est_s=est, not_before=past))) == ["vm/100"]
    by_source_key = {("sync", a.target): NOW + timedelta(hours=1)}  # the key is the OFFSITE group
    assert syncs(plan(sstate([a, b], sync_est_s=est, not_before=by_source_key))) == ["vm/100"]


def test_window_abort_finds_route_through_guest_with_nested_namespace():
    g = guest(100, ds=DS_A, offsite=DS_B, offsite_ns="site/sub", route_id=1)
    running = sync_task(100, ns="site/sub", upid="UPID:s")
    closed = route(1, dst_ns="site", window_open=False)
    actions = plan(sstate([g], routes=[closed], tasks=[running], snaps={}))
    assert kinds(actions, "abort") == [
        Action(kind="abort", ds=DS_B, ns="site/sub", group="vm/100", upid="UPID:s", reason="window_end")
    ]


def test_unrelated_closed_route_on_same_datastore_does_not_abort():
    g = guest(100, ds=DS_A, offsite=DS_B, offsite_ns="site", route_id=1)
    running = sync_task(100, ns="site", upid="UPID:s")
    mine = route(1, dst_ns="site")
    other = route(2, dst_ns="site", window_open=False)  # same target ns and source datastore
    assert not kinds(plan(sstate([g], routes=[mine, other], tasks=[running], snaps={})), "abort")


def test_two_guests_sharing_one_offsite_group_one_pull():
    a = sguest(100, "pve-node-1", cluster_id=1)
    b = sguest(100, "pve-node-1", cluster_id=2)  # the same vmid in another cluster, same groups
    st = sstate([a, b], clusters=[cluster(1), cluster(2)], pulls_per_direction={"pbs-a": 2, "pbs-b": 2})
    assert syncs(plan(st)) == ["vm/100"]


def test_pull_whose_guest_route_was_deleted_is_aborted():
    g = sguest(100, route_id=9)  # route 9 no longer exists
    running = sync_task(100, upid="UPID:s")
    assert kinds(plan(sstate([g], routes=[route(1)], tasks=[running], snaps={})), "abort") == [
        Action(kind="abort", ds=DS_B, ns="", group="vm/100", upid="UPID:s", reason="window_end")
    ]


def test_unfinished_snapshot_is_never_pulled():
    g = sguest(100)
    marked = Snap(time=DONE_TODAY, ended=None, verified=NOW - timedelta(hours=1), encrypted=True)
    assert syncs(plan(sstate([g], snaps={g.target: (marked,)}))) == []
    finished = {g.target: (replace(marked, ended=marked.time),)}
    assert syncs(plan(sstate([g], snaps=finished))) == ["vm/100"]
