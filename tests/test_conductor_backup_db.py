"""Stage 3 tables (migration 32): own backups, cluster and node switches, the cluster takeover (gated: they
TRUNCATE tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import psycopg.errors

from app import db

T0 = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)


def setUpModule() -> None:
    db.init_db()


def backup(cid: int, vmid: int = 100, **kw) -> int:
    fields = {"cluster_id": cid, "node": "pve-node-1", "vmid": vmid, "pbs_host": "pbs-frankfurt.example.com",
              "store": "nas-x1-volume1", "ns": "berlin", "grp": f"vm/{vmid}", "started_at": T0, "detail": "starting",
              **kw}  # fmt: skip
    return db.record_own_backup(**fields)


class OwnBackups(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_tasks, conductor_switches, conductor_takeover, conductor_cluster"
                " RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.com:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]

    def test_own_backup_roundtrip(self) -> None:
        task_id = backup(self.cid)
        (row,) = db.open_own_backups(self.cid)
        self.assertEqual((row["id"], row["kind"], row["vmid"], row["node"], row["upid"], row["detail"]),
                         (task_id, "backup", 100, "pve-node-1", "", "starting"))  # fmt: skip
        self.assertEqual((row["pbs_host"], row["store"], row["ns"], row["grp"]),
                         ("pbs-frankfurt.example.com", "nas-x1-volume1", "berlin", "vm/100"))  # fmt: skip
        db.adopt_own_task(task_id, "UPID:pve-node-1:0000ABCD:00112233:6745A1B2:vzdump:100:u@pve!t:")
        db.note_own_task(task_id, "")
        self.assertEqual(db.open_own_backups(self.cid)[0]["upid"][:5], "UPID:")
        db.finish_own_task(task_id, ended_at=T0 + timedelta(minutes=5), ok=True, detail="")
        self.assertEqual(db.open_own_backups(), [])
        (done,) = db.list_own_backups(T0 - timedelta(hours=1), self.cid)
        self.assertTrue(done["ok"])
        self.assertEqual(db.list_own_backups(T0 + timedelta(hours=1)), [])
        self.assertEqual(db.list_own_backups(T0 - timedelta(hours=1), self.cid + 1), [])

    def test_a_second_open_backup_of_a_guest_is_refused(self) -> None:
        first = backup(self.cid)
        with self.assertRaises(db.OwnBackupOpen):
            backup(self.cid)
        backup(self.cid, vmid=101)  # another guest is fine
        db.finish_own_task(first, ended_at=T0, ok=False, detail="job errors")
        backup(self.cid)  # after the end a new one is fine
        self.assertEqual(sorted(r["vmid"] for r in db.open_own_backups(self.cid)), [100, 101])

    def test_cluster_and_node_switches_are_accepted(self) -> None:
        db.set_switch("cluster", str(self.cid), "pause", T0 + timedelta(hours=1), "alice@example.com")
        db.set_switch("node", f"{self.cid}/pve-node-1", "maintenance", None, "alice@example.com")
        db.set_switch("cluster", "99", "stop", T0 - timedelta(minutes=1), "alice@example.com")  # expired
        rows = db.cluster_switch_rows(T0)
        self.assertEqual([(r["scope"], r["key"], r["state"]) for r in rows],
                         [("cluster", str(self.cid), "pause"), ("node", f"{self.cid}/pve-node-1", "maintenance")])  # fmt: skip
        with self.assertRaises(psycopg.errors.CheckViolation):
            db.set_switch("datacenter", "", "stop", None, "alice@example.com")

    def test_cluster_takeover_rows_open_only(self) -> None:
        job = db.remember_cluster_takeover(self.cid, "pve_backup_job", "backup-1", {"enabled": 1}, T0)
        db.remember_cluster_takeover(self.cid, "emergency_backup", "bs-emg-d-0123456789", {}, T0)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            db.remember_cluster_takeover(self.cid, "pve_backup_job", "backup-1", {"enabled": 1}, T0)
        with self.assertRaises(ValueError):
            db.remember_cluster_takeover(self.cid, "prune_job", "x", {}, T0)
        self.assertEqual([r["job_id"] for r in db.list_cluster_takeover(self.cid, kind="pve_backup_job")], ["backup-1"])
        self.assertEqual(len(db.list_cluster_takeover(self.cid)), 2)
        db.mark_restored(job, T0)
        self.assertEqual([r["job_id"] for r in db.list_cluster_takeover(self.cid)], ["bs-emg-d-0123456789"])
        self.assertEqual(len(db.list_cluster_takeover(self.cid, open_only=False)), 2)
        db.remember_cluster_takeover(self.cid, "pve_backup_job", "backup-1", {"enabled": 1}, T0)  # again after restore
        self.assertEqual(db.list_open_takeovers(), [])  # not a datastore's rows (the datastore pages never see them)

    def test_conductor_active_is_true_for_an_active_cluster(self) -> None:
        self.assertFalse(db.conductor_active())
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.assertFalse(db.conductor_active())
        db.set_conductor_cluster(self.cid, mode="active", active_since=T0)
        self.assertTrue(db.conductor_active())
        self.assertEqual(db.get_conductor_cluster(self.cid)["active_since"], T0)

    def test_attention_acks(self) -> None:
        db.sync_cluster_inventory(self.cid, [{"name": "pve-node-1", "status": "online"}],
                                  [{"node_name": "pve-node-1", "vmid": 100, "name": "web", "backup_kind": "daily",
                                    "last_backup_at": None}])  # fmt: skip
        self.assertEqual(db.attention_acks(self.cid), {})
        db.ack_attention(self.cid, 100, T0)
        db.ack_attention(self.cid, 100, T0 + timedelta(hours=1))
        self.assertEqual(db.attention_acks(self.cid), {100: T0 + timedelta(hours=1)})

    def test_migration_32_is_idempotent(self) -> None:
        from app import db_migrations

        self.addCleanup(db_migrations.run_migrations)
        stage2 = db.record_own_task(pbs_host="h", store="s", kind="verify", upid="UPID:h:1", started_at=T0)
        mine = backup(self.cid)
        db.set_switch("cluster", str(self.cid), "stop", None, "alice@example.com")
        db.remember_cluster_takeover(self.cid, "pve_backup_job", "backup-1", {"enabled": 1}, T0)
        before = (db.list_own_tasks(T0 - timedelta(days=1)), db.list_switches(), db.list_open_takeovers())
        (statements,) = [s for v, _d, s in db_migrations.MIGRATIONS if v == 32]
        for _ in range(2):
            with db.connect() as conn, conn.cursor() as cur:
                for statement in statements:
                    cur.execute(statement)
                conn.commit()
        after = (db.list_own_tasks(T0 - timedelta(days=1)), db.list_switches(), db.list_open_takeovers())
        self.assertEqual(after, before)
        rows = {r["id"]: r for r in after[0]}
        self.assertIsNone(rows[stage2]["cluster_id"])  # an own task of stage 2 keeps cluster_id NULL
        self.assertEqual((rows[stage2]["node"], rows[stage2]["vmid"]), ("", None))
        self.assertEqual(rows[mine]["cluster_id"], self.cid)

    def test_open_own_tasks_of_stage_2_still_returns_backup_rows(self) -> None:
        # Documents that the stage-2 executor's settle must skip them (backup_exec settles them).
        backup(self.cid)
        db.record_own_task(pbs_host="h", store="s", kind="verify", upid="UPID:h:2", started_at=T0)
        self.assertEqual(sorted(r["kind"] for r in db.open_own_tasks()), ["backup", "verify"])
        self.assertEqual([r["kind"] for r in db.open_own_backups()], ["backup"])
