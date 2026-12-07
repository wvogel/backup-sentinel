"""Stage 4: a route's own switch decides whether its pulls are real; the plans see what blocks a group's pull
(pure)."""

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
    state,
    sync_task,
    task,
    vsnap,
)

from app.services.conductor import dryrun
from app.services.conductor.engine import active_actions, real_state
from app.services.conductor.model import Action, Task
from app.services.conductor.planner import plan

DONE = DAY_START + timedelta(minutes=30)


def sguest(vmid, *, route_id=1, cluster_id=1, ns=""):
    return guest(vmid, ds=DS_A, ns=ns, offsite=DS_B, route_id=route_id, cluster_id=cluster_id)


def pullable(*guests):
    return {g.target: (vsnap(DONE - timedelta(days=1)), vsnap(DONE, verified=None)) for g in guests}


def sstate(guests, *, routes=(), clusters=None, snaps=None, **kw):
    return state(
        list(guests),
        datastores=[ds(DS_A, mode="off"), ds(DS_B, mode="off")],
        snaps=pullable(*guests) if snaps is None else snaps,
        routes=tuple(routes or (route(),)),
        clusters=clusters,
        **kw,
    )


def pulls(actions):
    return [a.group for a in kinds(actions, "start_sync")]


def test_an_active_route_pulls_a_guest_of_a_dry_run_cluster_in_the_real_plan() -> None:
    s = real_state(sstate([sguest(100)], clusters=[cluster(mode="dry_run")], routes=(route(mode="active"),)))
    actions = plan(s)
    assert pulls(actions) == ["vm/100"]
    assert [a.group for a in active_actions(actions, s) if a.kind == "start_sync"] == ["vm/100"]


def test_a_dry_run_route_starts_nothing_real_and_is_recorded_as_dry_run() -> None:
    s = sstate([sguest(100)], clusters=[cluster(mode="active")], routes=(route(mode="dry_run"),))
    real = real_state(s)
    assert pulls(plan(real)) == []
    (action,) = kinds(plan(s), "start_sync")
    assert dryrun._in_dry_run(action, s, {1: "dry_run"})
    assert not dryrun._in_dry_run(action, s, {1: "active"})


def test_a_route_left_off_follows_its_clusters_dry_run_in_the_dry_run_plan_only() -> None:
    s = sstate([sguest(100)], clusters=[cluster(mode="dry_run")], routes=(route(mode="off"),))
    assert pulls(plan(s)) == []  # off pulls nothing by itself
    assert pulls(plan(real_state(s))) == []
    as_dry = replace(s, routes=(route(mode="dry_run"),))
    (action,) = kinds(plan(as_dry), "start_sync")
    assert dryrun._in_dry_run(action, as_dry, {1: "off"})  # the cluster is in dry run
    active_cluster = replace(as_dry, clusters=(cluster(mode="active"),))
    assert not dryrun._in_dry_run(action, active_cluster, {1: "off"})


def test_cluster_pause_and_stop_hold_its_guests_pulls_on_an_active_route() -> None:
    soon = NOW + timedelta(hours=1)
    for clusters, extra in (
        ([cluster(mode="dry_run", pause_until=soon)], {}),
        ([cluster(mode="dry_run", stopped=True)], {}),
        ([cluster(mode="dry_run")], {"global_stopped": True}),
        ([cluster(mode="dry_run")], {"global_pause_until": soon}),
        ([], {}),  # the guest's cluster is not observed
    ):
        s = sstate([sguest(100)], clusters=clusters or [cluster(2)], routes=(route(mode="active"),), **extra)
        assert pulls(plan(real_state(s))) == []


def test_many_backups_a_day_still_one_pull_per_cycle_copying_the_newest() -> None:
    g = sguest(100)
    snaps = {g.target: tuple(vsnap(DAY_START + timedelta(hours=h)) for h in range(0, 24, 4) if DAY_START
                             + timedelta(hours=h) < NOW)}  # fmt: skip
    s = sstate(
        [g], routes=(route(mode="active"),), snaps=snaps, last_sync={g.offsite: CYCLE_START + timedelta(hours=1)}
    )
    assert kinds(plan(real_state(s)), "start_sync") == []
    s = replace(s, last_sync={g.offsite: CYCLE_START - timedelta(hours=1)})
    assert pulls(plan(real_state(s))) == ["vm/100"]


def test_nothing_new_to_copy_is_no_pull() -> None:
    g = sguest(100)
    newest = vsnap(DONE - timedelta(days=1))
    snaps = {g.target: (newest, vsnap(DONE, verified=None)), g.offsite: (newest,)}
    assert pulls(plan(real_state(sstate([g], routes=(route(mode="active"),), snaps=snaps)))) == []


def test_what_an_aborted_pull_left_behind_is_no_copy_the_pull_is_still_owed() -> None:
    # Seen live: a pull aborted at the window end left an unfinished snapshot (a directory without a manifest)
    # of the newest pullable source snapshot. It counted as "already offsite": the pull never resumed, the Run
    # tab did not list it as waiting, and the destination's verifies waited for it.
    g = sguest(100)
    newest = vsnap(DONE - timedelta(days=1))
    left_behind = replace(newest, ended=None, verified=None)
    snaps = {g.target: (newest, vsnap(DONE, verified=None)), g.offsite: (left_behind,)}
    s = real_state(sstate([g], routes=(route(mode="active"),), snaps=snaps))
    assert pulls(plan(s)) == ["vm/100"]
    from app.services.conductor.planner import pull_holds

    assert [h["counts"] for h in pull_holds(s)] == [{"next": 1}]


def test_a_running_job_into_the_namespace_holds_the_groups_pull() -> None:
    g = sguest(100)
    s = sstate([g], routes=(route(mode="active"),), tasks=[task("sync", ds_key=DS_B, ns="", src=DS_A, ours=False)])
    s = replace(s, pulls_per_direction={"pbs-a": 3, "pbs-b": 3})  # the line is free: only the namespace rule holds it
    assert kinds(plan(real_state(s)), "start_sync") == []
    # a sync into another namespace does not hold it
    s = replace(s, tasks=(task("sync", ds_key=DS_B, ns="other", src=DS_A, ours=False),))
    assert pulls(plan(real_state(s))) == ["vm/100"]


def test_a_sync_into_a_parent_namespace_holds_and_one_of_another_group_does_not() -> None:
    g = guest(100, ds=DS_A, offsite=DS_B, offsite_ns="site-a/inner", route_id=1)
    s = sstate([g], routes=(route(mode="active", dst_ns="site-a"),), pulls_per_direction={"pbs-a": 3, "pbs-b": 3})
    held = replace(s, tasks=(task("sync", ds_key=DS_B, ns="site-a", src=DS_A, ours=False),))
    assert pulls(plan(real_state(held))) == []
    other = replace(s, tasks=(task("sync", 101, ds_key=DS_B, ns="site-a/inner", src=DS_A, ours=False),))
    assert pulls(plan(real_state(other))) == ["vm/100"]


def test_start_sync_names_the_source_namespace() -> None:
    g = sguest(100, ns="site-src")
    (action,) = kinds(plan(real_state(sstate([g], routes=(route(mode="active"),)))), "start_sync")
    assert action.src_ns == "site-src" and action.src == DS_A and action.route_id == 1


def test_active_actions_pass_syncs_of_active_routes_and_own_sync_aborts_only() -> None:
    s = sstate([], routes=(route(1, mode="active"), route(2, mode="dry_run")))
    own = Task("sync", DS_B, "", "vm/100", "", DS_A, NOW, True, upid="UPID:own")
    foreign = Task("sync", DS_B, "", "vm/101", "", DS_A, NOW, False, upid="UPID:foreign")
    s = replace(s, tasks=(own, foreign))
    actions = [
        Action("start_sync", DS_B, group="vm/100", route_id=1),
        Action("start_sync", DS_B, group="vm/101", route_id=2),
        Action("start_sync", DS_B, group="vm/102"),
        Action("abort", DS_B, group="vm/100", upid="UPID:own", reason="window_end"),
        Action("abort", DS_B, group="vm/101", upid="UPID:foreign", reason="window_end"),
    ]
    chosen = active_actions(actions, s)
    assert [(a.kind, a.group) for a in chosen] == [("start_sync", "vm/100"), ("abort", "vm/100")]


def test_real_state_switches_every_route_not_active_off() -> None:
    s = sstate([], routes=(route(1, mode="active"), route(2, mode="dry_run"), route(3, mode="off")))
    assert [r.mode for r in real_state(s).routes] == ["active", "off", "off"]


# --- after the merge with stage 3: own backups and own pulls side by side ---


def _active_both(guests, *, datastores, snaps=None, **kw):
    """A cluster AND a route switched to active (the real plan of both stages at once)."""
    return real_state(
        state(
            list(guests),
            datastores=datastores,
            snaps=pullable(*guests) if snaps is None else snaps,
            routes=(route(mode="active"),),
            clusters=[cluster(mode="active")],
            **kw,
        )
    )


def test_an_own_pull_on_a_slow_datastore_holds_no_backup_and_two_writers_start() -> None:
    due = [guest(101, "pve-node-2", ds=DS_A), guest(102, "pve-node-3", ds=DS_A)]
    pull = sync_task(100, upid="UPID:own-pull")  # Backup Sentinel's own pull out of DS_A into DS_B
    for slow in ((DS_A,), (DS_A, DS_B)):
        stores = [ds(k, slow=k in slow, mode="active") for k in (DS_A, DS_B)]
        s = _active_both(due, datastores=stores, tasks=[pull], snaps={})
        chosen = active_actions(plan(s), s)
        assert sorted(a.group for a in chosen if a.kind == "start_backup") == ["vm/101", "vm/102"]
        assert not [a for a in chosen if a.kind == "abort"]  # the pull is never aborted for a backup


def test_an_own_backup_on_a_slow_end_holds_the_active_routes_pull_and_on_a_fast_one_does_not() -> None:
    g = sguest(100)
    backup = backup_task(200, "pve-node-9", ds_key=DS_A)  # Backup Sentinel's own backup of the active cluster
    for slow_end in (DS_A, DS_B):
        on_end = replace(backup, ds=slow_end)
        stores = [ds(k, slow=k == slow_end, mode="active") for k in (DS_A, DS_B)]
        s = _active_both([g], datastores=stores, tasks=[on_end])
        assert pulls(plan(s)) == []
    fast = [ds(DS_A, mode="active"), ds(DS_B, mode="active")]
    s = _active_both([g], datastores=fast, tasks=[backup])
    assert [a.group for a in active_actions(plan(s), s) if a.kind == "start_sync"] == ["vm/100"]


def test_the_night_window_gates_backups_not_pulls() -> None:
    g = sguest(100)
    snaps = {g.target: (vsnap(DONE - timedelta(days=1)),)}  # backup due today, and a pullable snapshot
    night_over = replace(cluster(mode="active"), night_end=NOW - timedelta(hours=1))
    s = real_state(sstate([g], clusters=[night_over], routes=(route(mode="active"),), snaps=snaps))
    chosen = active_actions(plan(s), s)
    assert [a.kind for a in chosen] == ["start_sync"]  # the pull follows its route's window, not the night
    # and the other way round: night open, the route's window closed -> the backup, no pull
    night_open = replace(night_over, night_end=NOW + timedelta(hours=1))
    closed = route(mode="active", window_open=False, window_end=None)
    s = real_state(sstate([g], clusters=[night_open], routes=(closed,), snaps=snaps))
    assert [a.kind for a in active_actions(plan(s), s)] == ["start_backup"]


# --- v3.43.9: no new verify on a slow datastore while the night's backups flow - and the pulls ---


def _slow_night(snaps, night_end, tasks=()):
    g = sguest(100)
    due = guest(101, "pve-node-2", ds=DS_A)  # a guest of the active cluster still due tonight on DS_A
    c = replace(cluster(mode="active"), night_end=night_end)
    gc_done = NOW - timedelta(days=1)  # no GC due (a due GC would hold the verify on its own)
    stores = [ds(DS_A, slow=True, mode="active", last_gc_end=gc_done), ds(DS_B, mode="active", last_gc_end=gc_done)]
    s = state([g, due], datastores=stores, snaps={g.target: snaps}, routes=(route(mode="active"),),
              clusters=[c], tasks=list(tasks))  # fmt: skip
    return real_state(s)


def test_the_slow_night_rule_holds_verifies_not_beyond_the_night_and_pulls_never_wait_for_it() -> None:
    fresh = vsnap(NOW - timedelta(minutes=15), verified=None)  # tonight's backup of vm/100: ended 5 min ago
    # the night flows into slow DS_A: no new verify there, and no pull out of it beside the chosen backup
    s = _slow_night((fresh,), NOW + timedelta(hours=2))
    actions = plan(s)
    assert [a.group for a in kinds(actions, "start_backup")] == ["vm/101"]
    assert not kinds(actions, "start_verify") and not kinds(actions, "start_sync")
    # the night is over: the verify runs (the rule never holds past the night window)
    s = _slow_night((fresh,), NOW - timedelta(minutes=1))
    assert [a.group for a in kinds(plan(s), "start_verify")] == ["vm/100"]
    # a pull never needs tonight's verify: it copies the newest VERIFIED snapshot (yesterday's) and goes first
    older = vsnap(NOW - timedelta(days=1))
    s = _slow_night((older, fresh), NOW - timedelta(minutes=1))
    actions = plan(s)
    # one pull and one verify side by side on slow DS_A
    assert pulls(actions) == ["vm/100"] and [a.group for a in kinds(actions, "start_verify")] == ["vm/100"]


# --- v3.43.11: guests gone from PVE ---


def test_a_guest_gone_from_pve_gets_its_last_snapshot_pulled_once_and_no_backup() -> None:
    g = replace(sguest(100), gone=True)
    yesterday = vsnap(DONE - timedelta(days=1))  # its last backup, made before it was deleted in PVE
    s = _active_both([g], datastores=[ds(DS_A, mode="active"), ds(DS_B, mode="active")],
                     snaps={g.target: (yesterday,)})  # fmt: skip
    actions = active_actions(plan(s), s)
    assert [a.kind for a in actions if a.kind in ("start_backup", "start_sync")] == ["start_sync"]
    # copied: nothing new will come (no backups of a gone guest), so nothing more is pulled; the copies stay
    s = replace(s, snaps={g.target: (yesterday,), g.offsite: (yesterday,)})
    assert not kinds(plan(s), "start_sync") and not kinds(plan(s), "start_backup")
