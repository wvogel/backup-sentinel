"""Stage 4: a route's emergency sync job (dead-man's switch). Pure parts first; the rest gated (TRUNCATEs)."""

import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conductor_factories import guest

from app.services.conductor import emergency_sync, observer
from app.services.conductor.settings import MARK

TZ = ZoneInfo("Europe/Berlin")
CYCLE = [4, "18:00"]  # Friday 18:00


def test_fire_at_is_the_next_cycle_start_plus_two_hours_two_hours_ahead() -> None:
    fire_at = emergency_sync.fire_at
    assert fire_at(datetime(2026, 12, 4, 15, 0, tzinfo=TZ), CYCLE, TZ) == datetime(2026, 12, 4, 20, 0, tzinfo=TZ)
    assert fire_at(datetime(2026, 12, 4, 18, 30, tzinfo=TZ), CYCLE, TZ) == datetime(2026, 12, 11, 20, 0, tzinfo=TZ)
    assert fire_at(datetime(2026, 12, 4, 18, 0, tzinfo=TZ), CYCLE, TZ) == datetime(2026, 12, 4, 20, 0, tzinfo=TZ)
    assert emergency_sync.schedule(datetime(2026, 12, 5, 9, 0, tzinfo=TZ), CYCLE, TZ) == "2026-12-11 20:00"
    # wall-clock across the DST change: still 20:00 local
    assert emergency_sync.schedule(datetime(2026, 3, 27, 21, 0, tzinfo=TZ), CYCLE, TZ) == "2026-04-03 20:00"


ROUTE = {"id": 1, "src_host": "pbs-berlin", "src_store": "nas-a", "src_ns": "site-a", "dst_host": "pbs-frankfurt",
         "dst_store": "nas-off", "dst_ns": ""}  # fmt: skip


def test_filters_exclude_guests_without_offsite_and_of_other_routes_only() -> None:
    src = ("pbs-berlin", "nas-a")
    mine = guest(100, ds=src, ns="site-a", offsite=("pbs-frankfurt", "nas-off"), route_id=1)
    other_route = guest(101, ds=src, ns="site-a/inner", offsite=("pbs-hamburg", "vault"), route_id=2)
    no_offsite = guest(102, ds=src, ns="site-a")
    elsewhere = guest(103, ds=src, ns="site-b")  # another namespace: the job does not read it anyway
    other_store = guest(104, ds=("pbs-berlin", "nas-b"), ns="site-a")
    got = emergency_sync.filters(ROUTE, [mine, other_route, no_offsite, elsewhere, other_store],
                                 base=["type:vm", "exclude:group:vm/9"])  # fmt: skip
    assert got == ["type:vm", "exclude:group:vm/9", "exclude:group:vm/101", "exclude:group:vm/102"]


def test_an_emergency_run_is_announced_once_and_counts_for_the_namespace() -> None:
    now = datetime(2026, 12, 6, 12, 0, tzinfo=TZ)
    jobs = [{"kind": "emergency_sync", "job_id": "bs-esync-0123456789abcdef", "route_id": 1}]
    run = {"kind": "sync", "job_id": "bs-esync-0123456789abcdef", "upid": "UPID:e", "host": "pbs-frankfurt",
           "store": "nas-off", "ns": "", "group": "", "started": now - timedelta(hours=3),
           "ended": now - timedelta(hours=1), "ok": True}  # fmt: skip
    other = {**run, "job_id": "s-1234abcd-0001", "upid": "UPID:o"}
    (found,) = emergency_sync.fired_since([run, other, {**run, "upid": "UPID:r", "ended": None}], jobs)
    assert (found["route_id"], found["upid"]) == (1, "UPID:e")
    g = guest(100, ds=("pbs-berlin", "nas-a"), offsite=("pbs-frankfurt", "nas-off"), route_id=1)
    last, _f = observer._sync_history(observer._History([run]), [g])
    assert last[g.offsite] == run["ended"]  # not an own pull job: it counts for the whole namespace


# --- gated -----------------------------------------------------------------------------------------------

DB = os.environ.get("BSENTINEL_DB_TESTS") == "1"
gated = pytest.mark.skipif(not DB, reason="set BSENTINEL_DB_TESTS=1 to run database tests")


@pytest.fixture
def w(monkeypatch):
    from offsite_world import OffsiteWorld

    from app import db

    db.init_db()
    world = OffsiteWorld(monkeypatch)
    emergency_sync.reset()
    from app.services.conductor import emergency

    emergency.reset()
    yield world
    world.close()


def _ensure(w, now):
    from app import db

    if not db.list_route_jobs(w.route_id, kind="sync_job"):
        db.remember_route_job(route_id=w.route_id, pbs_host="pbs-frankfurt.example.com", kind="sync_job",
                          job_id="s-1234abcd-0001", original={"owner": "root@pam", "schedule": "sat 18:15",
                                                              "group-filter": ["type:vm"]}, at=now)  # fmt: skip
    assert emergency_sync.ensure(w.route_id, now)
    (row,) = db.list_route_jobs(w.route_id, kind="emergency_sync")
    return row


@gated
def test_ensure_remembers_before_it_creates(w) -> None:
    from offsite_world import NOW

    from app import db

    seen = []
    original = w.dst._job_create

    def watch(params, kind):
        seen.append([r["job_id"] for r in db.list_route_jobs(w.route_id, kind="emergency_sync")])
        return original(params=params, kind=kind)

    w.dst._routes = [(p, m, watch if h == original else h) for p, m, h in w.dst._routes]
    row = _ensure(w, NOW)
    assert seen == [[row["job_id"]]]  # the row existed when the POST arrived
    job = w.dst.jobs["sync"][row["job_id"]]
    assert job["comment"].startswith(MARK) and job["owner"] == "root@pam" and "schedule" in job
    assert job["group-filter"][0] == "type:vm" and job["remove-vanished"] is False
    assert emergency_sync.ensure(w.route_id, NOW)  # a second ensure creates nothing more
    assert len([c for c in w.writes() if c[1] == "/config/sync"]) == 1


@gated
def test_ensure_skips_an_id_held_by_a_foreign_job(w) -> None:
    from offsite_world import NOW

    from app import db
    from app.services.conductor import offsite_ids

    route = db.get_conductor_route(w.route_id)
    w.dst.add_job("sync", offsite_ids.emergency_sync_job_id(route), store="nas-off", comment="not ours")
    row = _ensure(w, NOW)
    assert row["job_id"] == offsite_ids.emergency_sync_job_id(route, 1)


@gated
def test_push_writes_once_a_week_and_follows_filter_changes(w) -> None:
    from offsite_world import NOW

    row = _ensure(w, NOW)
    before = len(w.writes())
    for minute in range(1, 4):
        emergency_sync.push(NOW + timedelta(minutes=minute))
    assert len(w.writes()) == before  # nothing changed: nothing written
    later = NOW + timedelta(days=7)  # the next cycle start passed: the date moves one week
    old = w.dst.jobs["sync"][row["job_id"]]["schedule"]
    emergency_sync.push(later)
    assert w.dst.jobs["sync"][row["job_id"]]["schedule"] != old and len(w.writes()) == before + 1
    w.dst.jobs["sync"][row["job_id"]]["group-filter"] = ["type:ct"]  # drifted
    emergency_sync.push(later + timedelta(minutes=1))
    assert w.dst.jobs["sync"][row["job_id"]]["group-filter"] == ["type:vm"]


@gated
def test_push_survives_an_unreachable_pbs_and_skips_on_stop(w) -> None:
    from offsite_world import NOW

    from app import db

    row = _ensure(w, NOW)
    w.dst.deny("/config/sync")
    emergency_sync.push(NOW + timedelta(days=1))  # no exception
    assert emergency_sync.stale(w.route_id, NOW + timedelta(days=3))
    w.dst._denied.clear()
    db.set_switch("global", "", "stop", None, "admin")
    before = len(w.writes())
    emergency_sync.push(NOW + timedelta(days=1))
    assert len(w.writes()) == before and row["job_id"] in w.dst.jobs["sync"]


@gated
def test_stale_is_announced(w) -> None:
    from offsite_world import NOW

    _ensure(w, NOW)
    w.dst.deny("/config/sync")
    emergency_sync.push(NOW + timedelta(days=3))
    assert ("offsite_emergency_stale", "pbs-frankfurt.example.com/nas-off") in [n[:2] for n in w.notified]


@gated
def test_remove_deletes_only_the_marked_job(w) -> None:
    from offsite_world import NOW

    from app import db

    row = _ensure(w, NOW)
    w.dst.add_job("sync", "s-1234abcd-0001", store="nas-off", comment="weekly", schedule="sat 18:15")
    removed = emergency_sync.remove(w.route_id)
    assert removed
    assert row["job_id"] not in w.dst.jobs["sync"] and "s-1234abcd-0001" in w.dst.jobs["sync"]
    assert db.list_route_jobs(w.route_id, kind="emergency_sync") == []
    # a job under the remembered id that lost the mark is not deleted
    row = _ensure(w, NOW)
    w.dst.jobs["sync"][row["job_id"]]["comment"] = "a human took it"
    emergency_sync.remove(w.route_id)
    assert row["job_id"] in w.dst.jobs["sync"]


@gated
def test_the_emergency_job_takes_encrypted_only_from_todays_job(w) -> None:
    from offsite_world import NOW

    from app import db

    db.remember_route_job(route_id=w.route_id, pbs_host="pbs-frankfurt.example.com", kind="sync_job",
                          job_id="s-1234abcd-0001", original={"owner": "root@pam", "encrypted-only": False},
                          at=NOW)  # fmt: skip
    assert emergency_sync.ensure(w.route_id, NOW)
    (row,) = db.list_route_jobs(w.route_id, kind="emergency_sync")
    assert w.dst.jobs["sync"][row["job_id"]]["encrypted-only"] is False
