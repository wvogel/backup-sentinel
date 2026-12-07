"""End to end: the real conductor tick (`app.web.sync.conductor_tick`: emergency push, observer, planner,
dry run, executor) on a fake PVE and two fake PBS where EVERY switch is in dry run and verify, GC, prune and
protect are all due. Nothing but reads may reach either system (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fake_pbs import FakePbs
from fake_pve import FakePve

from app import db
from app.services import notifications, proxmox_progress
from app.services.conductor import (
    backup_exec,
    emergency,
    emergency_backup,
    emergency_sync,
    engine,
    executor,
    observer,
    readiness,
    restore_gate,
)
from app.web import sync

PVE_HOST = "pve-berlin.example.com"
SRC_HOST = "pbs-frankfurt.example.com"
OFF_HOST = "pbs-hamburg.example.com"
SRC_STORE, OFF_STORE = "nas-a", "vault-b"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
AUTHID = "sentinel@pbs!conductor"
RETENTION = {"keep-last": 1}


def setUpModule() -> None:
    db.init_db()


class DryRunWritesNothing(unittest.TestCase):
    def setUp(self) -> None:
        observer.reset()
        engine.reset()
        executor.reset()
        # The running-backups cache is keyed by cluster id; an earlier test's cluster with the same id (ids
        # restart after the TRUNCATE) must not answer for this one's fake PVE (order-dependent before).
        with proxmox_progress._cache_lock:
            proxmox_progress._cache.clear()
        emergency.reset()
        readiness.reset()
        # Isolation: everything a tick reads that other test files (or an earlier, aborted run on the same
        # database) may leave behind - in memory and in tables the TRUNCATE below would otherwise miss.
        for module in (backup_exec, emergency_backup, emergency_sync, restore_gate):
            module.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs,"
                " conductor_cluster, conductor_decisions, conductor_tasks, conductor_switches, conductor_takeover,"
                " notification_dedup, conductor_route_jobs, conductor_pull_slots, conductor_decision_days,"
                " scheduled_jobs RESTART IDENTITY CASCADE"
            )
            conn.commit()
        self._assert_tick_lock_free()
        db.create_cluster("pve-berlin", "pve-berlin", f"https://{PVE_HOST}:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.finalize_cluster_registration({"api_user": "sentinel@pve", "token_id": "sentinel@pve!conductor",
                                          "token_secret": "s", "fingerprint": "", "cluster_slug": "pve-berlin"})  # fmt: skip
        ids = {}
        for name, host in (("pbs-frankfurt", SRC_HOST), ("pbs-hamburg", OFF_HOST)):
            db.upsert_pbs_connection(
                self.cid, {"name": name, "api_url": f"https://{host}:8007", "api_token_id": AUTHID,
                           "api_token_secret": "s"},
            )  # fmt: skip
            ids[host] = next(c["id"] for c in db.list_pbs_connections(self.cid) if c["name"] == name)
        self.pve = FakePve(PVE_HOST)
        self.pve.add_storage("pbs-a", "pbs", datastore=SRC_STORE, **{"prune-backups": "keep-all=1"})
        self.src, self.off = FakePbs(SRC_HOST), FakePbs(OFF_HOST)
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        for fake, store, gc_days in ((self.src, SRC_STORE, 1), (self.off, OFF_STORE, 30)):
            fake.now = NOW
            fake.patch(patcher)
            fake.add_datastore(store)
            # GC due on the offsite store (its last a month ago); on the source the verify (a due GC would hold
            # it back there).
            fake.datastores[store]["gc"] = {"last-run-endtime": int((NOW - timedelta(days=gc_days)).timestamp()),
                                            "last-run-state": "OK"}  # fmt: skip
        self.pve.patch(patcher)  # after the PBS fakes: it chains to them
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}],
            [{"node_name": "pve1", "vmid": 100, "name": "vm100", "backup_kind": "daily", "last_backup_at": None}],
        )
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": SRC_HOST, "fingerprint": "", "datastore": SRC_STORE, "namespace": "",
              "pbs_id": ids[SRC_HOST]}],
        )  # fmt: skip
        rid = db.upsert_conductor_route(src_host=SRC_HOST, src_store=SRC_STORE, src_ns="", dst_host=OFF_HOST,
                                        dst_store=OFF_STORE, dst_ns="", remote_name="frankfurt")  # fmt: skip
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a", default_offsite_route=rid)
        # Three unverified snapshots (verify due), never pruned with a retention set (prune due), the oldest
        # protected at the source and its offsite copy not (protect due).
        for days in (3, 2, 1):
            when = NOW - timedelta(days=days)
            self.src.add_snapshot(SRC_STORE, "vm", "100", when, protected=days == 3)
            self.off.pull_from(self.src, SRC_STORE, OFF_STORE, "vm", "100", when)
        for host, store in ((SRC_HOST, SRC_STORE), (OFF_HOST, OFF_STORE)):
            db.set_conductor_datastore(host, store, mode="dry_run")
            db.set_conductor_namespace(host, store, "", RETENTION, RETENTION)
        for host, fake, store in ((SRC_HOST, self.src, SRC_STORE), (OFF_HOST, self.off, OFF_STORE)):
            rows = [{"backup_type": s["backup-type"], "backup_id": s["backup-id"], "backup_time": s["backup-time"],
                     "encrypted": False, "protected": s["protected"]} for s in fake.datastores[store]["snapshots"]]  # fmt: skip
            db.replace_pbs_snapshots(ids[host], {(store, ""): rows})
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE pbs_connections SET last_sync_at = %s WHERE id = %s", (NOW, ids[host]))
                conn.commit()
        observer.invalidate()
        notify = mock.patch.object(notifications, "notify_conductor")
        notify.start()
        self.addCleanup(notify.stop)

    def _assert_tick_lock_free(self) -> None:
        """A tick that finds the conductor's advisory lock taken is skipped silently (by design), and the test
        would then fail on missing decisions without saying why: name the holder instead (another process on
        this test database, or a thread of an earlier test)."""
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT l.pid, a.application_name, a.client_addr, a.backend_start, a.query FROM pg_locks l"
                " JOIN pg_stat_activity a ON a.pid = l.pid WHERE l.locktype = 'advisory' AND l.granted"
                " AND l.objid = %s AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())",
                (engine.CONDUCTOR_LOCK_ID & 0xFFFFFFFF,),
            )
            holders = [dict(r) for r in cur.fetchall()]
        self.assertEqual(holders, [], "the conductor's tick lock is held by someone else on this test database")

    def tick(self, at: datetime) -> None:
        for fake in (self.src, self.off):
            fake.now = at
        with mock.patch.object(sync, "datetime") as clock:
            clock.now.return_value = at
            sync.conductor_tick()

    def test_only_dry_run_switches_send_nothing_but_reads_while_everything_is_due(self) -> None:
        for minute in range(3):
            self.tick(NOW + timedelta(minutes=minute))
            self.assertIsNotNone(engine.last(), f"tick {minute} did not run or its observation failed")
        for name, fake in (("pve", self.pve), ("source PBS", self.src), ("offsite PBS", self.off)):
            self.assertEqual([c for c in fake.calls if c[0] != "GET"], [], name)
        self.assertTrue(self.pve.calls)  # PVE was asked (its running backups): reads only
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT DISTINCT kind, mode FROM conductor_decisions")
            recorded = {(r["kind"], r["mode"]) for r in cur.fetchall()}
            cur.execute("SELECT count(*) AS n FROM conductor_tasks")
            self.assertEqual(cur.fetchone()["n"], 0)  # nothing of Backup Sentinel's own was started
        # The work was due: the dry run recorded it (and nothing ran as "active").
        for kind in ("start_verify", "start_gc", "prune", "protect"):
            self.assertIn((kind, "dry_run"), recorded, recorded)
        self.assertNotIn("active", {mode for _kind, mode in recorded})
