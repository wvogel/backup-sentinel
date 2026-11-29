"""The readiness rows of stage 3 (gated: TRUNCATEs tables): dry run, undecided targets, the cluster's backup jobs,
the emergency backup jobs - in dry run and active."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db
from app.services.api_client import APIError
from app.services.conductor import emergency_backup, readiness, readiness_backup


def setUpModule() -> None:
    db.init_db()


class Reader:
    def __init__(self, jobs, rights=None):
        self.jobs = jobs
        self.rights = {"Datastore.Allocate": 1} if rights is None else rights

    def pve(self, cluster, path, query=None):
        if isinstance(self.jobs, Exception):
            raise self.jobs
        if path == "/access/permissions":
            return {query["path"]: dict(self.rights)} if self.rights else {}
        assert path == "/cluster/backup"
        return self.jobs


OWN = {"id": "bs-emg-d-0123456789", "type": "vzdump", "comment": emergency_backup.COMMENT, "enabled": 1}
FOREIGN = {"id": "backup-a", "type": "vzdump", "enabled": 1}


class ReadinessBackup(unittest.TestCase):
    def setUp(self) -> None:
        emergency_backup.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_cluster, conductor_takeover RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.com:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]

    def ctx(self, mode: str):
        db.set_conductor_cluster(self.cid, mode=mode)
        return SimpleNamespace(cluster={"id": self.cid}, mode=mode)

    def test_the_own_prefix_is_the_writers(self) -> None:
        from app.services.conductor import pve_write  # noqa: F401 - (tests may name it)

        self.assertEqual(readiness_backup._OWN_PREFIX, emergency_backup.JOB_PREFIX)

    def test_the_kinds_are_registered_in_the_active_group(self) -> None:
        self.assertTrue(set(readiness_backup.KINDS) <= set(readiness.ACTIVE))
        self.assertTrue(set(readiness_backup.KINDS) <= set(readiness._CHECKS))

    def test_cluster_dry_run_needs_no_minimum_time(self) -> None:
        # the operator removed the 24 h minimum on 2026-11-29
        (row,) = readiness_backup._cluster_dry_run(self.ctx("dry_run"), Reader([]))
        self.assertTrue(row.ok)
        (row,) = readiness_backup._cluster_dry_run(self.ctx("off"), Reader([]))
        self.assertFalse(row.ok)
        (row,) = readiness_backup._cluster_dry_run(self.ctx("active"), Reader([]))
        self.assertTrue(row.ok)

    def test_hourly_retention_is_a_cross_in_dry_run_and_active(self) -> None:
        """D3: an hourly guest whose resolved retention lacks keep-hourly; a gone guest does not count."""
        with db.connect() as conn, conn.cursor() as cur:
            for vmid in (100, 101):
                cur.execute("INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES"
                            " (%s, 'pve-node-1', %s, %s, 'daily')", (self.cid, vmid, f"vm{vmid}"))  # fmt: skip
            conn.commit()
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": "pbs-a", "server": "pbs-frankfurt.example.com",
                                               "fingerprint": "x", "datastore": "store-a", "namespace": ""}])  # fmt: skip
        ids = {g["vmid"]: g["id"] for g in db.list_cluster_guests(self.cid)}
        db.upsert_guest_conductor(ids[100], c_cadence="hourly", c_hourly_every=2)
        for mode in ("dry_run", "active"):
            (row,) = readiness_backup._hourly_retention(self.ctx(mode), Reader([]))
            self.assertFalse(row.ok)
            self.assertFalse(row.info)
            self.assertIn("vm100 (100)", row.detail)
            self.assertTrue(readiness_backup.blocks_activation(row))
        db.upsert_guest_conductor(ids[100], c_retention={"keep-hourly": 8, "keep-daily": 14})
        (row,) = readiness_backup._hourly_retention(self.ctx("active"), Reader([]))
        self.assertTrue(row.ok)

    def test_target_conflicts(self) -> None:
        with mock.patch.object(readiness_backup, "undecided", return_value=[(101, "mail")]):
            (row,) = readiness_backup._target_conflicts(self.ctx("dry_run"), Reader([]))
        self.assertFalse(row.ok)
        self.assertIn("mail (101)", row.detail)
        with mock.patch.object(readiness_backup, "undecided", return_value=[]):
            self.assertTrue(readiness_backup._target_conflicts(self.ctx("dry_run"), Reader([]))[0].ok)

    def test_cluster_jobs_in_dry_run_and_active_and_a_legacy_job(self) -> None:
        rows = readiness_backup._cluster_jobs(self.ctx("dry_run"), Reader([FOREIGN, OWN]))
        self.assertEqual([(r.ok, r.info) for r in rows], [(None, True)])  # a note: switched off at the takeover
        self.assertIn("backup-a", rows[0].detail)
        legacy = {"id": "cron-1", "enabled": 1}
        rows = readiness_backup._cluster_jobs(self.ctx("dry_run"), Reader([legacy]))
        self.assertIn(False, [r.ok for r in rows])
        rows = readiness_backup._cluster_jobs(self.ctx("active"), Reader([FOREIGN, OWN]))
        self.assertEqual([r.ok for r in rows], [False])  # drift: a foreign job enabled again
        rows = readiness_backup._cluster_jobs(self.ctx("active"), Reader([{**FOREIGN, "enabled": 0}, OWN]))
        self.assertEqual([r.ok for r in rows], [True])
        self.assertIsNone(readiness_backup._cluster_jobs(self.ctx("active"), Reader(APIError("down")))[0].ok)

    def test_emergency_backup_in_dry_run_and_active(self) -> None:
        wanted = [emergency_backup.WantedJob(OWN["id"], "pbs-a", "daily", True, (), (), "")]
        with mock.patch.object(emergency_backup, "wanted_for", return_value=wanted):
            rows = readiness_backup._emergency_backup(self.ctx("dry_run"), Reader([]))
            self.assertTrue(all(r.info for r in rows))
            self.assertEqual(
                [r.ok for r in readiness_backup._emergency_backup(self.ctx("active"), Reader([]))], [False]
            )
            self.assertEqual([r.ok for r in readiness_backup._emergency_backup(self.ctx("active"), Reader([OWN]))],
                             [True])  # fmt: skip
            db.remember_cluster_takeover(
                self.cid, "emergency_backup", OWN["id"], {}, datetime.now(UTC) - timedelta(days=3)
            )
            rows = readiness_backup._emergency_backup(self.ctx("active"), Reader([OWN]))
            self.assertEqual([r.key for r in rows], [f"emergency_backup:{OWN['id']}:stale"])

    def test_a_job_to_switch_off_needs_datastore_allocate_on_its_own_storage(self) -> None:
        job = {**FOREIGN, "storage": "local-dir"}
        rows = readiness_backup._cluster_jobs(self.ctx("dry_run"), Reader([job], rights={}))
        self.assertIn(("cluster_jobs:rights", False), [(r.key, r.ok) for r in rows])
        rows = readiness_backup._cluster_jobs(self.ctx("dry_run"), Reader([job]))
        self.assertNotIn("cluster_jobs:rights", [r.key for r in rows])
