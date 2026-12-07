"""Stage 4: "offsite läuft" follows Backup Sentinel's own pulls (its slot jobs) before the hourly job sync stores them,
and the offsite lane of a route shows own pulls as Backup Sentinel's (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import timedelta

import pytest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from offsite_world import NOW, SRC, OffsiteWorld

from app import db
from app.services import offsite_sync
from app.services.conductor import engine, proposal_store, timeline_view


def setUpModule() -> None:
    db.init_db()


@pytest.fixture
def w(monkeypatch):
    world = OffsiteWorld(monkeypatch)
    yield world
    world.close()
    engine.reset()


def test_offsite_display_shows_an_own_pull_before_the_hourly_job_sync(w) -> None:
    w.tick(NOW)
    (own,) = [r for r in w.own() if r["kind"] == "sync"]
    conns = db.list_pbs_connections()
    hosts = proposal_store.pbs_hosts(conns)
    targets = [
        {
            "storage_id": "pbs-a",
            "server": SRC,
            "datastore": "nas-a",
            "namespace": "",
            "fingerprint": "",
            "pbs_id": w.src_conn["id"],
        }
    ]
    jobs = offsite_sync._pull_jobs(conns, hosts, targets)
    (job, source) = next((j, s) for j, s in jobs if j["job_id"] == own["job_id"])
    assert source == (SRC, "nas-a", "") and job["pbs_id"] == w.dst_conn["id"] and job["remote_name"] == "berlin"
    db.replace_pve_pbs_targets(w.cid, targets)
    assert offsite_sync.watching(w.cid)  # an own pull from the cluster's datastore is open
    w.dst.finish(own["upid"])
    w.tick(NOW + timedelta(minutes=1))
    w.dst.finish([r for r in w.own() if r["kind"] == "sync"][-1]["upid"])
    w.tick(NOW + timedelta(minutes=2))
    assert not offsite_sync.watching(w.cid)


def test_the_offsite_lane_of_an_active_route_shows_own_pulls_solid_with_s(w) -> None:
    from app.services.conductor import executor

    w.tick(NOW)
    assert "offsite_no_free_slot" in timeline_view.HELD_REASONS
    assert executor.OUTCOME_UNKNOWN not in timeline_view.HELD_REASONS
    (own,) = [r for r in w.own() if r["kind"] == "sync"]
    rows = db.list_own_tasks_for_stores([(own["pbs_host"], own["store"])], NOW - timedelta(hours=1))
    assert [r["kind"] for r in rows] == ["sync"]  # the timeline draws it as Backup Sentinel's own bar ("S")
    # Seen live: without its route the bar's expected end ran straight through the closed window hours.
    assert own["route_id"] is not None and rows[0]["route_id"] == own["route_id"] and rows[0]["src_ns"] == own["src_ns"]
