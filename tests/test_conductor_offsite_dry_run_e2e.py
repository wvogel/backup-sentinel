"""Stage 4 end to end: the real conductor tick (emergency prune push, emergency sync push, observer, planner,
dry run, executor with its offsite part) where every switch - the route's own one included - is in dry run.
Nothing but reads may reach PVE or either PBS (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import test_conductor_dry_run_e2e as base

from app import db
from app.services.conductor import emergency_sync, observer


class OffsiteDryRunWritesNothing(base.DryRunWritesNothing):
    def setUp(self) -> None:
        super().setUp()
        emergency_sync.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_route_jobs, conductor_pull_slots RESTART IDENTITY")
            conn.commit()
        (route,) = db.list_conductor_routes()
        db.set_route_mode(route["id"], "dry_run")
        # the route's old sync job: a takeover would switch it off; a dry run never touches it
        self.off.add_job("sync", "s-1234abcd-0001", store=base.OFF_STORE, remote="frankfurt", schedule="sat 18:15",
                         **{"remote-store": "nas-a", "owner": "root@pam"})  # fmt: skip

    def test_a_dry_run_route_sends_nothing_either(self) -> None:
        for minute in range(3):
            self.tick(base.NOW.replace(minute=minute))
        for name, fake in (("pve", self.pve), ("source PBS", self.src), ("offsite PBS", self.off)):
            self.assertEqual([c for c in fake.calls if c[0] != "GET"], [], name)
        self.assertEqual(db.list_pull_slots(), [])
        self.assertEqual(db.list_route_jobs(), [])
        self.assertEqual(self.off.jobs["sync"]["s-1234abcd-0001"]["schedule"], "sat 18:15")

    def test_a_due_backup_and_a_due_pull_in_dry_run_send_nothing(self) -> None:
        """Stage 3 and stage 4 together: the cluster's backup AND the route's pull are due (and planned as dry
        run), still not one write reaches PVE or either PBS."""
        from app.services import proxmox_progress

        with proxmox_progress._cache_lock:  # the running-backup cache other tests filled (same cluster id)
            proxmox_progress._cache.clear()
            proxmox_progress._failed_nodes.clear()
        self.pve.add_node("pve1", version="9.2.18")
        self.pve.add_guest(100, "pve1")
        db.set_conductor_cluster(self.cid, mode="dry_run", start_time="00:00", night_end="23:59")
        # a verified, encrypted snapshot from before today's backup day, not offsite yet: backup due, pull due
        self.src.add_snapshot(base.SRC_STORE, "vm", "100", base.NOW - timedelta(hours=15), verified="ok",
                              encrypted=True)  # fmt: skip
        ids = {c["name"]: c["id"] for c in db.list_pbs_connections(self.cid)}
        for name, fake, store in (("pbs-frankfurt", self.src, base.SRC_STORE), ("pbs-hamburg", self.off,
                                                                                 base.OFF_STORE)):  # fmt: skip
            rows = [{"backup_type": s["backup-type"], "backup_id": s["backup-id"], "backup_time": s["backup-time"],
                     "encrypted": True, "verify_state": "ok", "finished": True, "protected": s["protected"]}
                    for s in fake.datastores[store]["snapshots"]]  # fmt: skip
            db.replace_pbs_snapshots(ids[name], {(store, ""): rows})
        observer.invalidate()
        for minute in range(3):
            self.tick(base.NOW.replace(minute=minute))
        for name, fake in (("pve", self.pve), ("source PBS", self.src), ("offsite PBS", self.off)):
            self.assertEqual([c for c in fake.calls if c[0] != "GET"], [], name)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT DISTINCT kind, mode FROM conductor_decisions")
            recorded = {(r["kind"], r["mode"]) for r in cur.fetchall()}
            cur.execute("SELECT count(*) AS n FROM conductor_tasks")
            self.assertEqual(cur.fetchone()["n"], 0)
        self.assertIn(("start_backup", "dry_run"), recorded, recorded)
        self.assertIn(("start_sync", "dry_run"), recorded, recorded)
        self.assertNotIn("active", {mode for _kind, mode in recorded})
