"""Stage 4: a route is switched to active through a checked takeover of its sync jobs, and handed back
(gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import timedelta

import pytest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from offsite_world import NOW, OLD_JOB, OffsiteWorld
from test_conductor_route_readiness import ready

from app import db
from app.services.conductor import engine, offsite_ids, route_takeover


def setUpModule() -> None:
    db.init_db()


@pytest.fixture
def w(monkeypatch):
    world = OffsiteWorld(monkeypatch)
    world.dst.add_job("sync", OLD_JOB, store="nas-off", remote="berlin", owner="root@pam", schedule="sat 18:15",
                      **{"remote-store": "nas-a", "transfer-last": 1, "encrypted-only": True, "verified-only": True,
                         "remove-vanished": False})  # fmt: skip
    ready(world)
    yield world
    world.close()
    engine.reset()


def esync(w):
    return offsite_ids.emergency_sync_job_id(db.get_conductor_route(w.route_id))


def test_take_refuses_and_writes_nothing_on_a_missing_right(w) -> None:
    w.dst.deny("/access/permissions")  # unknown -> "?" -> refused
    result = route_takeover.take(w.route_id, "admin", NOW, confirmed=True)
    assert not result.ok and result.refused and not w.writes()
    assert w.db_route()["mode"] == "dry_run"


def test_take_remembers_each_job_before_removing_its_schedule(w) -> None:
    seen = []
    original = w.dst._job_put

    def watch(params, kind, job):
        seen.append((job, [r["job_id"] for r in db.list_route_jobs(w.route_id, kind="sync_job")]))
        return original(params=params, kind=kind, job=job)

    w.dst._routes = [(p, m, watch if h == original else h) for p, m, h in w.dst._routes]
    result = route_takeover.take(w.route_id, "admin", NOW, confirmed=False)
    assert result.ok and result.disabled == [OLD_JOB], result.refused
    assert seen[0] == (OLD_JOB, [OLD_JOB])  # the row existed when the PUT arrived
    assert "schedule" not in w.dst.jobs["sync"][OLD_JOB]
    (row,) = db.list_route_jobs(w.route_id, kind="sync_job")
    assert row["original"]["schedule"] == "sat 18:15" and row["original"]["owner"] == "root@pam"
    assert esync(w) in w.dst.jobs["sync"]
    slot0 = offsite_ids.pull_job_id(db.get_conductor_route(w.route_id), 0)
    assert slot0 in w.dst.jobs["sync"] and w.dst.jobs["sync"][slot0]["owner"] == "root@pam"
    assert w.db_route()["mode"] == "active"
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT new_value FROM settings_audit_log WHERE key = 'conductor.route_activate' ORDER BY id")
        rows = cur.fetchall()
    assert rows and "dry_run -> active" in rows[-1]["new_value"]


def test_take_needs_the_confirmation_when_it_would_copy_less(w) -> None:
    w.vmids = (100,)  # vm/101 is in the source but no guest of this route any more
    from app.services.conductor import observer

    engine._set_last((observer.Observation(w.state(NOW)), []))
    result = route_takeover.take(w.route_id, "admin", NOW, confirmed=False)
    assert not result.ok and [c.key for c in result.refused] == ["route_coverage"] and not w.writes()
    result = route_takeover.take(w.route_id, "admin", NOW, confirmed=True)
    assert result.ok


def test_take_stopping_half_way_can_be_handed_back(w) -> None:
    w.dst.add_job("sync", "s-1234abcd-0002", store="nas-off", remote="berlin", owner="root@pam", schedule="sun 2:00",
                  **{"remote-store": "nas-a", "transfer-last": 1, "encrypted-only": True})  # fmt: skip
    w.dst.jobs["sync"]["s-1234abcd-0002"]["ns"] = ""  # a second exact job (same route fields)
    calls = {"n": 0}
    original = w.dst._job_put

    def second_fails(params, kind, job):
        calls["n"] += 1
        if calls["n"] == 2:
            from fake_pbs import _Reject

            raise _Reject(500, "disk full")
        return original(params=params, kind=kind, job=job)

    w.dst._routes = [(p, m, second_fails if h == original else h) for p, m, h in w.dst._routes]
    result = route_takeover.take(w.route_id, "admin", NOW, confirmed=True)
    assert not result.ok and result.failed and len(result.disabled) == 1
    assert w.db_route()["mode"] == "dry_run"
    w.dst._routes = [(p, m, original if h == second_fails else h) for p, m, h in w.dst._routes]
    back = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=1))
    assert back.ok and w.dst.jobs["sync"][OLD_JOB]["schedule"] == "sat 18:15"
    assert w.dst.jobs["sync"]["s-1234abcd-0002"]["schedule"] == "sun 2:00"


def test_hand_back_restores_exactly_the_remembered_schedule(w) -> None:
    before = dict(w.dst.jobs["sync"][OLD_JOB])
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    result = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=5))
    assert result.ok and result.restored == [OLD_JOB] and result.skipped == []
    assert w.dst.jobs["sync"][OLD_JOB] == before
    assert not [j for j in w.dst.jobs["sync"] if j.startswith("bs-")]  # own jobs gone
    assert db.list_route_jobs(w.route_id) == [] and db.list_pull_slots() == []


def test_hand_back_reports_a_changed_job_and_keeps_own_pulls_running(w) -> None:
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    w.tick(NOW)  # one own pull runs
    (pull,) = w.running_pulls()
    w.dst.jobs["sync"][OLD_JOB]["schedule"] = "sat 1:00"  # a human switched it on again
    result = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=5))
    assert result.skipped == [OLD_JOB] and w.dst.jobs["sync"][OLD_JOB]["schedule"] == "sat 1:00"
    assert not [c for c in w.dst.calls if c[0] == "DELETE" and "/tasks/" in c[1]]
    assert w.db_route()["mode"] == "dry_run" and not w.dst.jobs["sync"].get(esync(w))
    assert w.running_pulls() == [pull]
    # the busy slot job stays until its pull ended; the executor deletes it then
    assert db.list_pull_slots()


def test_hand_back_restores_an_edited_and_skips_a_deleted_job(w) -> None:
    w.dst.add_job("sync", "s-1234abcd-0002", store="nas-off", remote="berlin", owner="root@pam", schedule="sun 2:00",
                  **{"remote-store": "nas-a", "transfer-last": 1, "encrypted-only": True})  # fmt: skip
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    w.dst.jobs["sync"][OLD_JOB]["owner"] = "backup@pbs"  # edited
    del w.dst.jobs["sync"]["s-1234abcd-0002"]  # deleted
    result = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=5))
    # review I7: an edit that keeps the place (here the owner) is restored and reported; a deleted job is skipped
    assert result.skipped == ["s-1234abcd-0002"] and result.restored == [OLD_JOB]
    assert w.dst.jobs["sync"][OLD_JOB]["schedule"] == "sat 18:15" and "owner" in result.changed[0]


# --- review C1: a half-way take or an incomplete hand back is never a dead end ---


def _fail_put(w, which: int):
    calls = {"n": 0}
    original = w.dst._job_put

    def failing(params, kind, job):
        calls["n"] += 1
        if calls["n"] == which:
            from fake_pbs import _Reject

            raise _Reject(500, "disk full")
        return original(params=params, kind=kind, job=job)

    w.dst._routes = [(p, m, failing if h == original else h) for p, m, h in w.dst._routes]
    return lambda: setattr(w.dst, "_routes", [(p, m, original if h == failing else h) for p, m, h in w.dst._routes])


def _second_job(w):
    w.dst.add_job("sync", "s-1234abcd-0002", store="nas-off", remote="berlin", owner="root@pam", schedule="sun 2:00",
                  **{"remote-store": "nas-a", "transfer-last": 1, "encrypted-only": True, "verified-only": True})  # fmt: skip


def test_a_stopped_take_offers_hand_back_and_a_retry_keeps_the_remembered_schedule(w) -> None:
    from app.services.conductor import route_view

    _second_job(w)
    undo = _fail_put(w, 2)
    first = route_takeover.take(w.route_id, "admin", NOW, confirmed=True)
    undo()
    assert not first.ok and first.disabled == [OLD_JOB]
    switch = route_view.route_switch(w.db_route(), NOW)
    assert switch["can_hand_back"] and sorted(switch["still_off"]) == [OLD_JOB, "s-1234abcd-0002"]
    second = route_takeover.take(w.route_id, "admin", NOW + timedelta(minutes=2), confirmed=True)
    assert second.ok, (second.failed, second.refused)
    rows = {r["job_id"]: r["original"] for r in db.list_route_jobs(w.route_id, kind="sync_job")}
    assert rows[OLD_JOB]["schedule"] == "sat 18:15" and rows["s-1234abcd-0002"]["schedule"] == "sun 2:00"
    back = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=3))
    assert back.ok and w.dst.jobs["sync"][OLD_JOB]["schedule"] == "sat 18:15"


def test_an_incomplete_hand_back_keeps_the_emergency_job_and_the_rows_and_notifies(w, monkeypatch) -> None:
    from app.services import notifications
    from app.services.conductor import emergency_sync, route_view

    sent = []
    monkeypatch.setattr(notifications, "notify_conductor", lambda kind, subject, detail="", **kw: sent.append(kind))
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    undo = _fail_put(w, 1)
    back = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=1))
    undo()
    assert not back.ok and back.failed and not back.emergency_left
    assert esync(w) in w.dst.jobs["sync"]  # the dead-man's switch stays while a job has no schedule
    assert [r["job_id"] for r in db.list_route_jobs(w.route_id, kind="sync_job")] == [OLD_JOB]
    assert "offsite_hand_back_incomplete" in sent
    assert w.db_route()["mode"] == "dry_run" and route_view.route_switch(w.db_route(), NOW)["can_hand_back"]
    before = w.dst.jobs["sync"][esync(w)]["schedule"]
    emergency_sync.push(NOW + timedelta(days=7))  # still pushed although the route is not active
    assert w.dst.jobs["sync"][esync(w)]["schedule"] != before
    again = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(days=7, minutes=1))
    assert again.ok and w.dst.jobs["sync"][OLD_JOB]["schedule"] == "sat 18:15" and esync(w) not in w.dst.jobs["sync"]


def test_the_route_notice_line() -> None:
    from app.services.conductor import route_view

    assert route_view.notice({}) is None
    ok = route_view.notice({"route_takeover": "handed_back", "route": "3"})
    assert ok["ok"] and not ok["sticky"]
    bad = route_view.notice({"route_takeover": "hand_back_partial", "route": "3"})
    assert not bad["ok"] and bad["sticky"] and bad["msg"]
    assert route_view.notice({"route_takeover": "<script>", "route": "3"}) is None


# --- review I1: the emergency push never recreates the job of a route just handed back ---


def test_a_push_with_a_stale_route_after_a_hand_back_recreates_nothing(w) -> None:
    from app.services.conductor import emergency_sync

    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    stale = db.get_conductor_route(w.route_id)  # what a push listed just before the hand back
    assert route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=1)).ok
    emergency_sync._push(stale, NOW + timedelta(minutes=1))
    assert not [j for j in w.dst.jobs["sync"] if j.startswith("bs-esync-")]
    assert db.list_route_jobs(w.route_id, kind="emergency_sync") == []
    assert emergency_sync.ensure(w.route_id, NOW) is False  # not wanted any more


def test_the_push_waits_for_nobody_and_skips_while_the_engine_lock_is_held(w) -> None:
    from app.services.conductor import emergency_sync
    from app.services.conductor.engine import CONDUCTOR_LOCK_ID

    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    before = len(w.writes())
    with db.advisory_lock(CONDUCTOR_LOCK_ID) as lock:
        assert lock.acquired
        emergency_sync.push(NOW + timedelta(days=7))
    assert len(w.writes()) == before
    emergency_sync.push(NOW + timedelta(days=7))
    assert len(w.writes()) == before + 1


# --- review I7: a harmless edit does not leave a job without its schedule ---


def test_hand_back_restores_a_job_whose_comment_or_keys_changed_and_reports_it(w) -> None:
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    w.dst.jobs["sync"][OLD_JOB]["comment"] = "edited by a human"
    w.dst.jobs["sync"][OLD_JOB]["resync-corrupt"] = False  # a key a PBS upgrade added
    result = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=1))
    assert result.ok and result.restored == [OLD_JOB] and w.dst.jobs["sync"][OLD_JOB]["schedule"] == "sat 18:15"
    assert result.changed and "comment" in result.changed[0] and "resync-corrupt" in result.changed[0]


def test_hand_back_leaves_a_job_that_copies_another_place_off_and_keeps_its_row(w) -> None:
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    w.dst.jobs["sync"][OLD_JOB]["remote-store"] = "nas-b"
    result = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=1))
    assert not result.ok and "schedule" not in w.dst.jobs["sync"][OLD_JOB]
    assert [r["job_id"] for r in db.list_route_jobs(w.route_id, kind="sync_job")] == [OLD_JOB]


# --- review I5: the drift guard runs for an active route ---


def test_the_push_runs_the_drift_guard_hourly_and_notifies(w, monkeypatch) -> None:
    from app.services import notifications
    from app.services.conductor import emergency_sync

    sent = []
    monkeypatch.setattr(notifications, "notify_conductor",
                        lambda kind, subject, detail="", **kw: sent.append((kind, detail)))  # fmt: skip
    emergency_sync.reset()
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    w.dst.jobs["sync"][OLD_JOB]["schedule"] = "sat 1:00"  # a human switched the old job on again
    emergency_sync.push(NOW + timedelta(minutes=1))
    assert [d for k, d in sent if k == "offsite_foreign_job"] and OLD_JOB in sent[-1][1]
    sent.clear()
    emergency_sync.push(NOW + timedelta(minutes=2))  # not again within the hour
    assert not [k for k, _d in sent if k == "offsite_foreign_job"]
    emergency_sync.push(NOW + timedelta(hours=1, minutes=2))
    assert [k for k, _d in sent if k == "offsite_foreign_job"]


# --- re-review N1: a half-taken route keeps a weekly fallback copy and a daily reminder ---


def test_a_half_taken_route_lets_the_emergency_job_fire_weekly_and_reminds(w, monkeypatch) -> None:
    from datetime import UTC, datetime

    from app.services import notifications
    from app.services.conductor import emergency_sync

    sent = []
    monkeypatch.setattr(notifications, "notify_conductor", lambda kind, subject, detail="", **kw: sent.append(kind))
    _second_job(w)
    undo = _fail_put(w, 2)
    assert not route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    undo()
    assert w.db_route()["mode"] == "dry_run"
    emergency_sync.push(NOW + timedelta(minutes=1))  # P1b: the push makes the job for the half-taken route
    (job_id,) = [j for j in w.dst.jobs["sync"] if j.startswith("bs-esync-")]
    first = w.dst.jobs["sync"][job_id]["schedule"]
    assert first == "2026-12-11 20:00" and "offsite_hand_back_incomplete" in sent
    # 30 minutes before it fires: an active route would move it a week on; this one must not
    emergency_sync.push(datetime(2026, 12, 11, 18, 30, tzinfo=UTC))
    assert w.dst.jobs["sync"][job_id]["schedule"] == first
    # after its date: the next cycle
    emergency_sync.push(datetime(2026, 12, 11, 21, 0, tzinfo=UTC))
    assert w.dst.jobs["sync"][job_id]["schedule"] == "2026-12-18 20:00"


def test_an_active_route_still_moves_the_emergency_job_ahead(w) -> None:
    from datetime import UTC, datetime

    from app.services.conductor import emergency_sync

    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=True).ok
    emergency_sync.push(datetime(2026, 12, 11, 18, 30, tzinfo=UTC))
    assert w.dst.jobs["sync"][esync(w)]["schedule"] == "2026-12-18 20:00"


# --- no dead jobs: the taken-over sync job is deleted and comes back with the hand-back ---


def test_the_taken_over_sync_job_is_deleted_and_the_hand_back_creates_it_again(w) -> None:
    from offsite_world import DST

    from app.services.conductor import executor, job_tidy

    before = dict(w.dst.jobs["sync"][OLD_JOB])
    w.dst.add_job("sync", "s-manual-other", store="nas-other", remote="berlin", **{"remote-store": "nas-a"})
    assert route_takeover.take(w.route_id, "admin", NOW, confirmed=False).ok
    w.dst.add_job("sync", "s-manual-off", store="nas-off", remote="berlin", **{"remote-store": "nas-z"})
    db.set_conductor_datastore(DST, "nas-off", mode="active")
    result = job_tidy.tidy(DST, "nas-off", executor.connection_for(DST), NOW)
    assert ("sync", OLD_JOB) in result.deleted and ("sync", "s-manual-off") in result.deleted, result
    left = set(w.dst.jobs["sync"])
    assert OLD_JOB not in left and "s-manual-off" not in left
    assert "s-manual-other" in left and esync(w) in left  # another datastore's job and Backup Sentinel's own stay
    (row,) = db.list_route_jobs(w.route_id, kind="sync_job")
    assert row["original"][job_tidy.DELETED] and row["original"]["schedule"] == "sat 18:15"
    back = route_takeover.hand_back(w.route_id, "admin", NOW)
    assert back.ok and back.restored == [OLD_JOB], back
    assert w.dst.jobs["sync"][OLD_JOB] == before
    assert db.list_route_jobs(w.route_id, kind="sync_job") == []


def test_a_sync_job_is_not_tidied_where_no_active_route_pulls(w) -> None:
    from offsite_world import DST

    from app.services.conductor import executor, job_tidy

    w.dst.add_job("sync", "s-manual-off", store="nas-off", remote="berlin", **{"remote-store": "nas-z"})
    db.set_conductor_datastore(DST, "nas-off", mode="active")  # the route is still in dry run
    result = job_tidy.tidy(DST, "nas-off", executor.connection_for(DST), NOW)
    assert not [d for d in result.deleted if d[0] == "sync"] and "s-manual-off" in w.dst.jobs["sync"]
