"""With only dry-run switches the production tick (app.web.sync.conductor_tick: emergency prune push, emergency
backup push, engine with the executor) sends ZERO non-GET calls to PVE and PBS - also with Backup Sentinel's stage-3
modules in place and backups due (gated: TRUNCATEs tables)."""

import os
import unittest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import pytest
from fake_pbs import FakePbs
from fake_pve import FakePve

from app import db
from app.services.conductor import backup_exec, emergency, emergency_backup, emergency_sync, engine, executor, observer
from app.web import sync

PVE = "pve-berlin.example.com"
PBS = "pbs-frankfurt.example.com"


def setUpModule() -> None:
    db.init_db()


class ZeroWrites(unittest.TestCase):
    def setUp(self) -> None:
        for module in (observer, engine, executor, backup_exec, emergency_backup, emergency, emergency_sync):
            module.reset()
        from app.services import proxmox_progress

        with proxmox_progress._cache_lock:  # the running-backup cache other tests filled (same cluster id)
            proxmox_progress._cache.clear()
            proxmox_progress._failed_nodes.clear()
        # stage 4: the route tables too - a route left active by another test would push its emergency sync job
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_tasks, conductor_switches, conductor_takeover, conductor_cluster,"
                " conductor_datastore, conductor_decisions, pbs_connections, conductor_route,"
                " conductor_route_jobs, conductor_pull_slots RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", f"https://{PVE}:8006", "secret")
        db.finalize_cluster_registration({"cluster_slug": "pve-berlin", "api_user": "backup-sentinel@pve",
                                          "token_id": "sentinel", "token_secret": "s", "fingerprint": ""})  # fmt: skip
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.sync_cluster_inventory(self.cid, [{"name": "pve-node-1", "status": "online"}],
                                  [{"node_name": "pve-node-1", "vmid": v, "name": f"g{v}", "backup_kind": "daily",
                                    "last_backup_at": None} for v in (100, 101)])  # fmt: skip
        db.upsert_pbs_connection(self.cid, {"name": "pbs-frankfurt", "api_url": f"https://{PBS}:8007",
                                            "api_token_id": "sentinel@pbs!conductor", "api_token_secret": "s"})  # fmt: skip
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": "pbs-a", "server": PBS, "fingerprint": "",
                                               "datastore": "nas-x1-volume1", "namespace": "", "pbs_id": pbs_id}])  # fmt: skip
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a")
        db.set_conductor_datastore(PBS, "nas-x1-volume1", mode="dry_run")
        self.mp = pytest.MonkeyPatch()
        self.addCleanup(self.mp.undo)
        self.pve = FakePve(PVE)
        self.pve.add_node("pve-node-1", version="9.2.18")
        self.pve.add_guest(100, "pve-node-1")
        self.pve.add_guest(101, "pve-node-1")
        self.pve.add_storage("pbs-a")
        self.pve.add_job("backup-a", storage="pbs-a", schedule="21:00", all="1")
        self.pbs = FakePbs(PBS)
        self.pbs.add_datastore("nas-x1-volume1")
        self.pbs.permissions["/system/tasks"] = {"Sys.Audit": 1}
        self.pbs.patch(self.mp)
        self.pve.patch(self.mp)

    def test_the_production_tick_sends_no_write_in_dry_run(self) -> None:
        for _ in range(3):
            sync.conductor_tick()
        self.assertEqual(self.pve.writes(), [])
        self.assertEqual([c for c in self.pbs.calls if c[0] != "GET"], [])
        self.assertEqual(db.open_own_backups(), [])
        self.assertIsNotNone(engine.last())  # the tick really observed and planned

    def test_an_active_datastore_with_a_dry_run_cluster_sends_nothing_to_pve(self) -> None:
        from datetime import UTC, datetime, timedelta
        from zoneinfo import ZoneInfo

        from app.config import DEFAULT_TIMEZONE

        # The tick reads the wall clock: a night window around it (a fixed 00:00-23:59 one is closed at 23:59).
        here = datetime.now(ZoneInfo(DEFAULT_TIMEZONE))
        start, end = f"{here - timedelta(hours=1):%H:%M}", f"{here + timedelta(hours=3):%H:%M}"
        db.set_conductor_datastore(PBS, "nas-x1-volume1", mode="active")
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a", start_time=start, night_end=end)
        for _ in range(2):
            sync.conductor_tick()
        self.assertEqual(self.pve.writes(), [])
        rows = db.list_conductor_decisions(datetime(2000, 1, 1, tzinfo=UTC), "dry_run")
        self.assertTrue(any(r["kind"] == "start_backup" for r in rows), "the dry run planned a backup")
