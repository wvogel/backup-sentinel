"""Stage 4: the executor pulls a guest's group through Backup Sentinel's own slot job (gated: TRUNCATEs tables)."""

import os
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest import mock

import pytest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_factories import DS_A, DS_B, guest, route, state, vsnap
from offsite_world import DST, NOW, OLD_JOB, SRC, TOKEN, OffsiteWorld

from app import db
from app.services.api_client import APIError
from app.services.conductor import engine, executor, observer, sync_exec
from app.services.conductor.settings import MARK


def setUpModule() -> None:
    db.init_db()


@pytest.fixture
def w(monkeypatch):
    world = OffsiteWorld(monkeypatch)
    yield world
    world.close()


@pytest.fixture
def w2(monkeypatch):
    world = OffsiteWorld(monkeypatch, pulls=2)
    yield world
    world.close()


def syncs(world):
    return [r for r in world.own() if r["kind"] == "sync"]


def reasons(world):
    return [d["reason"] for d in world.decisions() if d["kind"] == "start_sync"]


def test_a_due_guest_is_pulled_through_a_prepared_own_job(w) -> None:
    w.tick(NOW)
    (own,) = syncs(w)
    assert own["grp"] == "vm/100" and own["job_id"].startswith("bs-pull-") and own["upid"]
    assert own["route_id"] == w.route_id and (own["src_host"], own["src_store"]) == ("pbs-berlin.example.com", "nas-a")
    job = w.dst.jobs["sync"][own["job_id"]]
    assert job["group-filter"] == ["group:vm/100"] and "schedule" not in job and job["comment"].startswith(MARK)
    assert [c[1] for c in w.writes()][-2:] == ["/config/sync/" + own["job_id"], f"/admin/sync/{own['job_id']}/run"]
    (slot,) = db.list_pull_slots(w.route_id)
    assert (slot["grp"], slot["job_id"]) == ("vm/100", own["job_id"])
    # the pull ends: the next tick settles it and pulls the next guest through the same slot
    w.dst.finish(own["upid"])
    w.tick(NOW + timedelta(minutes=1))
    rows = syncs(w)
    assert rows[0]["ok"] is True and rows[1]["grp"] == "vm/101" and rows[1]["job_id"] == own["job_id"]
    assert w.dst.jobs["sync"][own["job_id"]]["group-filter"] == ["group:vm/101"]
    copies = {s["backup-id"] for s in w.dst.datastores["nas-off"]["snapshots"]}
    assert copies == {"100"}
    w.dst.finish(rows[1]["upid"])
    w.tick(NOW + timedelta(minutes=2))  # both pulled this cycle: nothing more
    assert len(w.runs()) == 2


def test_the_pull_runs_as_the_groups_owner_and_a_new_group_gets_the_route_owner(w) -> None:
    w.dst.add_snapshot("nas-off", "vm", "100", NOW - timedelta(days=8), owner="root@pam")
    db.remember_route_job(route_id=w.route_id, pbs_host=DST, kind="sync_job", job_id=OLD_JOB,
                          original={"owner": "backup@pbs", "schedule": "sat 18:15"}, at=NOW)  # fmt: skip
    w.tick(NOW)
    (new,) = syncs(w)  # the group without a copy goes first
    assert new["grp"] == "vm/101" and w.dst.jobs["sync"][new["job_id"]]["owner"] == "backup@pbs"
    w.dst.finish(new["upid"])
    assert next(t for t in w.dst.tasks if t["upid"] == new["upid"])["status"] == "OK"
    assert w.dst.datastores["nas-off"]["groups"][("", "vm", "101")]["owner"] == "backup@pbs"
    w.tick(NOW + timedelta(minutes=1))
    own = syncs(w)[1]
    assert own["grp"] == "vm/100" and w.dst.jobs["sync"][own["job_id"]]["owner"] == "root@pam"  # the group's owner


def test_crash_between_run_and_record_starts_no_second_pull_and_does_not_abort(w) -> None:
    w.fail_next_record()  # db.record_own_task raises once
    w.tick(NOW)
    w.tick(NOW + timedelta(minutes=1))
    assert len(w.runs()) == 1
    assert not [c for c in w.writes() if c[0] == "DELETE"]
    assert syncs(w) == []
    w.window_open = False  # even at window end: the unrecorded run is not ours, it is never aborted
    w.tick(NOW + timedelta(minutes=2))
    assert not [c for c in w.writes() if c[0] == "DELETE"] and len(w.running_pulls()) == 1


def test_the_fresh_read_sees_a_sync_into_the_namespace(w) -> None:
    w.dst.add_job("sync", OLD_JOB, store="nas-off", remote="berlin", **{"remote-store": "nas-a"})
    obs_state = w.state(NOW)  # planned before the old job runs
    w.dst.request("POST", f"/api2/json/admin/sync/{OLD_JOB}/run")  # someone presses "Run now" meanwhile
    from app.services.conductor import engine
    from app.services.conductor.observer import Observation

    real = engine.real_state(obs_state)
    actions = engine.active_actions(engine.plan(real), real)
    assert [a.kind for a in actions] == ["start_sync"]
    executor.act(actions, Observation(obs_state), NOW)
    assert reasons(w) == ["offsite_namespace_pull_running"] and syncs(w) == []
    assert [c[1] for c in w.runs()] == [f"/admin/sync/{OLD_JOB}/run"]  # the human's run only


def test_a_run_without_upid_is_adopted_next_tick(w) -> None:
    w.dst.run_answer = "null"
    w.tick(NOW)
    (own,) = syncs(w)
    assert own["upid"] == "" and own["detail"] == executor.UNKNOWN
    w.tick(NOW + timedelta(minutes=1))
    (own,) = syncs(w)
    (running,) = w.running_pulls()
    assert own["upid"] == running["upid"] and len(w.runs()) == 1


def test_window_end_aborts_an_own_pull_exactly_once(w) -> None:
    w.tick(NOW)
    w.window_open = False
    w.tick(NOW + timedelta(minutes=1))
    w.tick(NOW + timedelta(minutes=2))
    deletes = [c for c in w.writes() if c[0] == "DELETE" and "/tasks/" in c[1]]
    assert len(deletes) == 1
    (own,) = syncs(w)
    assert own["detail"].startswith("aborted: window_end")
    w.tick(NOW + timedelta(minutes=3))
    (own,) = syncs(w)
    assert own["ended_at"] is not None and own["ok"] is None  # aborted by Backup Sentinel: no failure to back off from


def test_global_stop_aborts_own_pulls_and_pause_does_not(w) -> None:
    w.tick(NOW)
    db.set_switch("global", "", "pause", NOW + timedelta(hours=1), "admin")
    w.tick(NOW + timedelta(minutes=1))
    assert not [c for c in w.writes() if c[0] == "DELETE"]
    db.set_switch("global", "", "stop", None, "admin")
    w.tick(NOW + timedelta(minutes=2))
    w.tick(NOW + timedelta(minutes=3))
    assert len([c for c in w.writes() if c[0] == "DELETE" and "/tasks/" in c[1]]) == 1
    assert syncs(w)[0]["detail"].startswith(executor.STOP_DETAIL)


def test_a_route_switched_back_between_plan_and_write_gets_nothing(w, monkeypatch) -> None:
    real = db.get_conductor_route
    calls = {"n": 0}

    def switched_back(route_id):
        calls["n"] += 1
        row = real(route_id)
        return {**row, "mode": "dry_run"} if calls["n"] > 1 else row  # active at the first read only

    monkeypatch.setattr(db, "get_conductor_route", switched_back)
    w.tick(NOW)
    assert w.runs() == [] and syncs(w) == []
    assert not [c for c in w.writes() if c[0] == "PUT"]
    assert reasons(w) == ["offsite_route_not_active"]


def test_a_403_holds_pulls_on_that_route_and_notifies_nothing_twice(w) -> None:
    w.dst.deny("/admin/sync", "POST")
    w.tick(NOW)
    (own,) = syncs(w)
    assert own["ok"] is False and own["detail"] == executor.PERMISSION
    w.tick(NOW + timedelta(minutes=1))
    assert len(w.runs()) == 1  # held: not tried again
    assert reasons(w)[-1] == executor.PERMISSION_HELD
    assert [n for n in w.notified if n[0] == "offsite_pull_failed"] == []


def test_a_failed_pull_backs_off_and_notifies_once(w) -> None:
    w.tick(NOW)
    (own,) = syncs(w)
    w.dst.finish(own["upid"], ok=False, status="sync failed with some errors.")
    w.tick(NOW + timedelta(minutes=1))
    rows = syncs(w)
    assert rows[0]["ok"] is False
    assert [n[:2] for n in w.notified if n[0] == "offsite_pull_failed"] == [
        ("offsite_pull_failed", "pbs-frankfurt.example.com/nas-off/vm/100")
    ]
    # the plan's view still had vm/100 open: its group held (never repeated), the next guest takes the line
    assert [r["grp"] for r in rows] == ["vm/100", "vm/101"]
    w.tick(NOW + timedelta(minutes=2))
    assert [r["grp"] for r in syncs(w)] == ["vm/100", "vm/101"]
    w.dst.finish(syncs(w)[1]["upid"])
    w.tick(NOW + timedelta(minutes=3))
    assert len(w.runs()) == 2  # vm/100 is backed off, not pulled again at once


def test_two_slots_pull_two_groups_and_never_one_group_twice(w2) -> None:
    w2.tick(NOW)
    rows = syncs(w2)
    assert sorted(r["grp"] for r in rows) == ["vm/100", "vm/101"]
    assert len({r["job_id"] for r in rows}) == 2
    w2.tick(NOW + timedelta(minutes=1))
    assert len(w2.runs()) == 2


def test_the_limit_per_link_holds_the_second_pull_until_the_first_ended(monkeypatch) -> None:
    world = OffsiteWorld(monkeypatch, pulls=2, link=1)
    try:
        world.tick(NOW)
        assert [r["grp"] for r in syncs(world)] == ["vm/100"]
        world.tick(NOW + timedelta(minutes=1))  # the first still runs: nothing beside it on this link
        assert len(world.runs()) == 1
    finally:
        world.close()


def test_the_limit_per_link_is_rechecked_by_the_executor(monkeypatch) -> None:
    # The planner is taken out (as if the limit was set after the plan): the executor alone holds the second pull,
    # in the same tick by its own count and in the next one by the pull it sees running.
    from app.services.conductor import planner

    monkeypatch.setattr(planner, "_line_free", lambda ctx, src, dst: True)
    world = OffsiteWorld(monkeypatch, pulls=2, link=1)
    try:
        world.tick(NOW)
        assert len(syncs(world)) == 1
        assert executor.GUARD_ONE_START in reasons(world)
        world.tick(NOW + timedelta(minutes=1))
        assert len(world.runs()) == 1
    finally:
        world.close()


def test_idle_slot_jobs_of_a_route_no_longer_active_are_deleted(w) -> None:
    w.tick(NOW)
    (own,) = syncs(w)
    db.set_route_mode(w.route_id, "dry_run")
    w.tick(NOW + timedelta(minutes=1))  # still running: kept
    assert own["job_id"] in w.dst.jobs["sync"]
    w.dst.finish(own["upid"])
    db.set_switch("global", "", "pause", NOW + timedelta(hours=1), "admin")  # the tick runs on the dry run alone
    db.set_conductor_cluster(w.cid, mode="dry_run")
    w.tick(NOW + timedelta(minutes=2))
    assert own["job_id"] not in w.dst.jobs["sync"] and db.list_pull_slots() == []
    assert len(w.runs()) == 1


def test_an_idle_slot_job_of_an_active_route_goes_after_the_grace_and_the_next_pull_makes_it_again(w) -> None:
    w.tick(NOW)
    (own,) = syncs(w)
    w.dst.finish(own["upid"])
    w.window_open = False  # nothing new starts: the slot stays idle
    w.tick(NOW + timedelta(minutes=1))
    w.tick(NOW + timedelta(minutes=2))  # the first tick that sees it idle starts the grace
    assert own["job_id"] in w.dst.jobs["sync"]
    w.tick(NOW + timedelta(minutes=2) + sync_exec.SLOT_IDLE_GRACE)
    assert own["job_id"] not in w.dst.jobs["sync"] and db.list_pull_slots() == []
    w.window_open = True
    w.tick(NOW + timedelta(hours=1))  # the next pull creates its slot job again and runs
    assert own["job_id"] in w.dst.jobs["sync"] and len(w.runs()) == 2


def test_a_foreign_job_under_a_slot_id_is_never_touched(w) -> None:
    from app.services.conductor import offsite_ids

    route = db.get_conductor_route(w.route_id)
    slot0 = offsite_ids.pull_job_id(route, 0)
    w.dst.add_job("sync", slot0, store="nas-off", remote="berlin", comment="a human's job")
    w.tick(NOW)
    assert w.dst.jobs["sync"][slot0] == {"id": slot0, "store": "nas-off", "remote": "berlin",
                                          "comment": "a human's job"}  # fmt: skip
    assert reasons(w) == ["offsite_no_free_slot"]


def test_the_executor_does_nothing_without_an_active_route(w) -> None:
    db.set_route_mode(w.route_id, "dry_run")
    db.set_conductor_cluster(w.cid, mode="dry_run")
    w.tick(NOW)
    w.tick(NOW + timedelta(minutes=1))
    assert w.writes() == [] and w.writes(w.src) == []


def test_overdue_groups_after_a_missed_cycle() -> None:
    g = guest(100, ds=DS_A, offsite=DS_B, route_id=1)
    snaps = {g.target: (vsnap(NOW_F - timedelta(days=1)),)}
    r = route(mode="active", cycle_start=NOW_F - timedelta(days=2))
    s = state([g], snaps=snaps, routes=(r,))
    assert sync_exec.overdue_groups(s) == [g.offsite]  # never pulled
    s = replace(s, last_sync={g.offsite: NOW_F - timedelta(days=5)})
    assert sync_exec.overdue_groups(s) == []
    s = replace(s, last_sync={g.offsite: NOW_F - timedelta(days=10)})
    assert sync_exec.overdue_groups(s) == [g.offsite]
    assert sync_exec.overdue_groups(replace(s, routes=(replace(r, mode="dry_run"),))) == []
    copied = replace(s, snaps={**snaps, g.offsite: snaps[g.target]})
    assert sync_exec.overdue_groups(copied) == []
    # what an aborted pull left behind (unfinished) is no copy: still overdue
    left = replace(s, snaps={**snaps, g.offsite: (replace(snaps[g.target][0], ended=None, verified=None),)})
    assert sync_exec.overdue_groups(left) == [g.offsite]


def test_reasons_have_texts_in_both_languages() -> None:
    from app.i18n import tl

    for lang in ("de", "en"):
        for reason in sync_exec.REASONS:
            key = f"conductor.reason.{reason}"
            assert tl(lang, key) != key


def test_the_writer_refusal_of_another_auth_id_leaves_the_pull_running(w) -> None:
    w.tick(NOW)
    (own,) = syncs(w)
    assert TOKEN in own["upid"]
    run = executor._Run(executor.observer.Observation(w.state(NOW)), NOW, db.list_pbs_connections())
    other = {**own, "upid": own["upid"].replace(TOKEN, "root@pam")}
    assert sync_exec._send_abort(run, other, "aborted: test") is False
    assert not [c for c in w.writes() if c[0] == "DELETE"]
    assert [n[0] for n in w.notified if n[0] == "offsite_pull_not_aborted"] == ["offsite_pull_not_aborted"]
    assert sync_exec._send_abort(run, other, "aborted: test") is False  # notified once, not every tick
    assert len([n for n in w.notified if n[0] == "offsite_pull_not_aborted"]) == 1


NOW_F = NOW


def test_api_error_without_status_on_run_is_unknown_and_not_repeated(w, monkeypatch) -> None:
    from app.services.conductor import pbs_write

    def no_answer(conn, job_id, **_kw):
        raise APIError("connection lost")

    monkeypatch.setattr(pbs_write, "run_pull", no_answer)
    w.tick(NOW)
    (own,) = syncs(w)
    assert own["detail"] == executor.UNKNOWN and own["upid"] == ""
    w.tick(NOW + timedelta(minutes=1))
    w.tick(NOW + timedelta(minutes=2))
    assert len([r for r in syncs(w) if r["grp"] == "vm/100"]) == 1  # not run again blindly while unknown


def test_a_cluster_stop_aborts_with_its_own_reason(w) -> None:
    w.tick(NOW)
    db.set_switch("cluster", str(w.cid), "stop", None, "alice@example.com")  # stage 3's per-cluster stop
    w.tick(NOW + timedelta(minutes=1))
    (own,) = syncs(w)
    assert own["detail"].startswith(sync_exec.CLUSTER_STOP_DETAIL)
    assert [d["reason"] for d in w.decisions() if d["kind"] == "abort"] == [sync_exec.CLUSTER_STOP]


def test_a_cluster_stop_set_after_the_observation_aborts_from_the_fresh_switches(w) -> None:
    w.tick(NOW)
    stale = observer.Observation(w.state(NOW + timedelta(minutes=1)))  # observed before the stop
    db.set_switch("cluster", str(w.cid), "stop", None, "alice@example.com")
    with mock.patch.object(engine.observer, "observe_full", return_value=stale):
        engine.tick(NOW + timedelta(minutes=1), act=executor.act)
    (own,) = syncs(w)
    assert own["detail"].startswith(sync_exec.CLUSTER_STOP_DETAIL)
    assert [d["reason"] for d in w.decisions() if d["kind"] == "abort"] == [sync_exec.CLUSTER_STOP]
    assert executor.GLOBAL_STOP not in [d["reason"] for d in w.decisions()]


def test_a_cluster_pause_aborts_nothing_and_starts_nothing(w) -> None:
    w.tick(NOW)
    (first,) = syncs(w)
    db.set_switch("cluster", str(w.cid), "pause", NOW + timedelta(hours=2), "alice@example.com")
    w.dst.finish(first["upid"])
    w.tick(NOW + timedelta(minutes=1))
    rows = syncs(w)
    assert len(rows) == 1 and not str(rows[0]["detail"] or "").startswith(executor.ABORT_PREFIX)
    assert not [d for d in w.decisions() if d["kind"] == "abort"]


def test_cluster_held_reads_stage_3s_cluster_switches(w) -> None:
    assert sync_exec.cluster_held(w.cid, NOW) is False
    assert sync_exec.cluster_held(None, NOW) is False
    db.set_switch("cluster", str(w.cid), "pause", NOW + timedelta(hours=1), "alice@example.com")
    assert sync_exec.cluster_held(w.cid, NOW) is True
    assert sync_exec.cluster_held(w.cid, NOW + timedelta(hours=2)) is False  # the pause ran out
    db.set_switch("cluster", str(w.cid), "stop", None, "alice@example.com")
    assert sync_exec.cluster_held(w.cid, NOW + timedelta(days=3)) is True  # a stop holds until "continue"
    db.clear_switch("cluster", str(w.cid))
    assert sync_exec.cluster_held(w.cid, NOW) is False


def test_a_cluster_pause_set_after_the_plan_holds_the_pull_before_the_write(w) -> None:
    real = sync_exec.cluster_held

    def paused_now(cluster_id, now):
        db.set_switch("cluster", str(w.cid), "pause", now + timedelta(hours=1), "alice@example.com")
        return real(cluster_id, now)

    with mock.patch.object(sync_exec, "cluster_held", side_effect=paused_now):
        w.tick(NOW)
    assert not syncs(w) and not w.runs()
    assert executor.HELD_BY_SWITCH in reasons(w)


def test_no_slot_job_is_created_once_the_route_was_switched_back(w, monkeypatch) -> None:
    real = db.get_conductor_route
    calls = {"n": 0}

    def switched_back(route_id):
        calls["n"] += 1
        row = real(route_id)
        return {**row, "mode": "dry_run"} if calls["n"] > 1 else row

    monkeypatch.setattr(db, "get_conductor_route", switched_back)
    w.tick(NOW)
    assert not [c for c in w.writes() if c[1] == "/config/sync"]  # no slot job created


def test_a_backup_started_on_a_slow_source_after_the_observation_holds_the_pull(w) -> None:
    # stage 3's own backup writes to the route's source datastore: the fresh read before the run sees it
    db.set_conductor_datastore(SRC, "nas-a", slow=True)
    stale = observer.Observation(w.state(NOW))  # observed before the backup started
    w.src._new_task("backup", "nas-a:vm/200")
    with mock.patch.object(engine.observer, "observe_full", return_value=stale):
        engine.tick(NOW, act=executor.act)
    assert not w.runs() and sync_exec.END_BUSY in reasons(w)
    db.set_conductor_datastore(SRC, "nas-a", slow=False)  # a fast source: the pull goes beside the backup
    w.tick(NOW + timedelta(minutes=1))
    assert len(w.runs()) == 1


def test_beside_a_verify_on_a_slow_source_one_pull_starts_and_no_second(w2) -> None:
    # A verify started after the observation: the fresh read before the run lets ONE pull go beside it.
    w = w2
    db.set_conductor_datastore(SRC, "nas-a", slow=True)
    stale = observer.Observation(w.state(NOW))  # both pulls planned: no verify seen yet
    w.src._new_task("verify", "nas-a:vm/900")
    with mock.patch.object(engine.observer, "observe_full", return_value=stale):
        engine.tick(NOW, act=executor.act)
    assert len(w.runs()) == 1 and sync_exec.END_BUSY in reasons(w)
    w.tick(NOW + timedelta(minutes=1))  # observed now: the planner itself starts no second beside the verify
    assert len(w.runs()) == 1


# --- v3.43.7/9 for pulls: an own pull that ended but is not settled yet ---


def test_an_ended_unsettled_pull_holds_its_group_but_not_the_line(w2) -> None:
    from app.services.conductor import planner

    w = w2
    w.vmids = (100, 101, 102)
    w.src.add_snapshot("nas-a", "vm", "102", NOW - timedelta(days=1), verified="ok", encrypted=True)
    w.tick(NOW)
    (first, _second) = syncs(w)
    w.dst.finish(first["upid"])  # ended on PBS, the own row still open (settled only after the next plan)
    state = w.state(NOW + timedelta(minutes=1))
    # the observer lists the new copy only after the next snapshot sync: the plan does not see it yet
    state = engine.real_state(replace(state, snaps={k: v for k, v in state.snaps.items() if k[0] != DST}))
    planned = [a.group for a in planner.plan(state) if a.kind == "start_sync"]
    assert first["grp"] not in planned  # never planned again from the state before the settle
    assert planned == ["vm/102"]  # the line is free: the next guest goes


def test_an_ended_unsettled_pull_is_not_pulled_again(w2) -> None:
    w = w2
    w.tick(NOW)
    assert len(syncs(w)) == 2  # two slots: both guests pulled
    for row in syncs(w):
        w.dst.finish(row["upid"])
    w.tick(NOW + timedelta(minutes=1))
    w.tick(NOW + timedelta(minutes=2))
    assert len(w.runs()) == 2 and all(r["ok"] is True for r in syncs(w))


def test_the_executor_refuses_a_plan_made_before_the_settle(w2) -> None:
    w = w2
    w.tick(NOW)
    for row in syncs(w):
        w.dst.finish(row["upid"])
    early = w.state(NOW + timedelta(minutes=1))
    # a plan that missed the open pulls' hold and the copies they made (both come with the settle)
    old = observer.Observation(
        replace(early, not_before={}, snaps={k: v for k, v in early.snaps.items() if k[0] != DST})
    )
    with mock.patch.object(engine.observer, "observe_full", return_value=old):
        engine.tick(NOW + timedelta(minutes=1), act=executor.act)
    assert len(w.runs()) == 2
    assert reasons(w)[-2:] == [sync_exec.PULLED_THIS_CYCLE] * 2


def test_an_open_pull_of_unknown_outcome_holds_its_group_while_open(w2, monkeypatch) -> None:
    from app.services.conductor import planner

    w = w2
    w.tick(NOW)
    (own, _other) = syncs(w)
    w.dst.finish(own["upid"])
    monkeypatch.setattr(executor, "settle", lambda *a, **kw: None)  # the settle keeps failing
    later = w.state(NOW + timedelta(hours=3))
    later = engine.real_state(replace(later, snaps={k: v for k, v in later.snaps.items() if k[0] != DST}))
    assert own["grp"] not in [a.group for a in planner.plan(later) if a.kind == "start_sync"]


def test_a_pull_that_found_nothing_to_copy_is_no_alarm(w) -> None:
    w.tick(NOW)
    (own,) = syncs(w)
    snap = next(s for s in w.src.datastores["nas-a"]["snapshots"] if s["backup-id"] == "100")
    w.dst.add_snapshot("nas-off", "vm", "100", snap["backup-time"])  # already there: the run copies nothing
    w.dst.finish(own["upid"])
    w.tick(NOW + timedelta(minutes=1))
    assert syncs(w)[0]["ok"] is True
    assert not [n for n in w.notified if n[0] == "offsite_pull_failed"]
    assert ("pbs-frankfurt.example.com", "nas-off", "", "vm/100") not in sync_exec.overdue_groups(
        w.state(NOW + timedelta(minutes=2))
    )


def test_the_night_summary_counts_backups_only_never_pulls(w) -> None:
    from app.services.conductor import timeline_view

    w.tick(NOW)
    assert len(syncs(w)) == 1  # an own pull ran (with its guest's cluster on the decision row)
    since = NOW - timedelta(days=1)
    assert db.list_own_backups(since, w.cid) == [] and db.list_backup_decisions(w.cid, since) == []
    detail = timeline_view.load_night_detail(w.cid, {"mode": "active"}, NOW + timedelta(minutes=1))
    assert detail["counts"]["due"] == 0 and detail["open"] == [] and detail["failed"] == []


def test_a_pull_that_copied_nothing_is_pulled_again_once_a_snapshot_is_pullable(w2) -> None:
    # Seen live (v4.35.0): the plan owed the pull again, and the executor's own guard still refused it as
    # "pulled this cycle" - both must count an empty pull alike.
    w = w2
    w.tick(NOW)
    first = syncs(w)
    for row in first:
        w.dst.finish(row["upid"])
    w.tick(NOW + timedelta(minutes=1))
    w.tick(NOW + timedelta(minutes=2))
    assert len(w.runs()) == 2  # both pulled, the cycle is done
    db.note_pull_fetched(first[0]["id"], [])  # its log: "no new data to pull"
    w.tick(NOW + timedelta(minutes=3))
    assert len(w.runs()) == 2  # nothing became pullable since: it stands for the cycle
    vmid = first[0]["grp"].split("/")[1]
    w.src.add_snapshot("nas-a", "vm", vmid, NOW + timedelta(minutes=5), verified="ok", encrypted=True)
    w.tick(NOW + timedelta(minutes=10))
    assert len(w.runs()) == 3 and syncs(w)[-1]["grp"] == first[0]["grp"]
