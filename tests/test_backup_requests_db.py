"""Backups on request (migration 54): the request rows and the provenance on own backups (gated: TRUNCATE)."""

import os
import unittest
from datetime import UTC, datetime, timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db

T0 = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def setUpModule() -> None:
    db.init_db()


def request(cid: int, vmid: int = 100, **kw) -> int:
    fields = {"cluster_id": cid, "vmid": vmid, "run": "now", "comment": "", "protect_days": 7,
              "requested_by": "admin", "requested_at": T0, "not_before": T0, "expires_at": T0 + DAY, **kw}  # fmt: skip
    return db.create_backup_request(**fields)


def snapshot(rid: int, until: datetime | None = T0 + 7 * DAY) -> None:
    db.set_backup_request_snapshot(rid, pbs_host="pbs-a.example.com", store="store1", ns="site", grp="vm/100",
                                   snapshot_time=T0, protect_until=until)  # fmt: skip


class Requests(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_tasks, conductor_backup_requests RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("pve-a", "pve-a", "https://pve-a.example.com:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-a")["id"]

    def test_one_open_request_per_guest(self) -> None:
        first = request(self.cid, comment="before the update")
        with self.assertRaises(db.BackupRequestOpen):
            request(self.cid)
        request(self.cid, 101)
        self.assertEqual([r["vmid"] for r in db.open_backup_requests(self.cid)], [100, 101])
        self.assertEqual(db.get_backup_request(first)["comment"], "before the update")
        self.assertTrue(db.end_backup_request(first, outcome="withdrawn", at=T0))
        self.assertFalse(db.end_backup_request(first, outcome="failed", at=T0))  # ended once
        self.assertEqual(db.get_backup_request(first)["outcome"], "withdrawn")
        request(self.cid)  # a new one after the first ended

    def test_protection_lifecycle(self) -> None:
        rid = request(self.cid)
        self.assertEqual(db.request_protections(), [])  # still open
        db.end_backup_request(rid, outcome="ok", at=T0)
        self.assertEqual(db.request_protections(), [])  # no snapshot yet
        snapshot(rid)
        (row,) = db.request_protections()
        self.assertEqual((row["grp"], row["snapshot_time"], row["protected_at"]), ("vm/100", T0, None))
        db.mark_request_protected(rid, T0 + timedelta(minutes=1))
        self.assertTrue(db.ask_request_release(rid, T0 + DAY))
        self.assertFalse(db.ask_request_release(rid, T0 + DAY))
        db.release_backup_request(rid, at=T0 + DAY, release="manual")
        self.assertEqual(db.request_protections(), [])
        self.assertEqual(db.get_backup_request(rid)["release"], "manual")

    def test_no_protection_and_notes(self) -> None:
        rid = request(self.cid, protect_days=0, comment="before the update")
        db.end_backup_request(rid, outcome="ok", at=T0)
        snapshot(rid, None)
        self.assertEqual(db.request_protections(), [])
        self.assertEqual([r["id"] for r in db.request_notes()], [rid])
        db.mark_request_notes(rid, T0)
        self.assertEqual(db.request_notes(), [])

    def test_listed_for_the_page(self) -> None:
        old = request(self.cid, requested_at=T0 - 30 * DAY)
        db.end_backup_request(old, outcome="ok", at=T0 - 30 * DAY)
        failed = request(self.cid, requested_at=T0 - 20 * DAY)
        db.end_backup_request(failed, outcome="failed", at=T0 - 20 * DAY)
        snapshot(old, T0 + DAY)  # still protected: listed although old
        recent = request(self.cid)
        ids = [r["id"] for r in db.list_backup_requests(self.cid, 100, since=T0 - 7 * DAY)]
        self.assertEqual(ids, [recent, old])
        self.assertEqual(db.list_backup_requests(self.cid, 101, since=T0 - 7 * DAY), [])

    def test_an_own_backup_carries_its_request(self) -> None:
        rid = request(self.cid)
        task = db.record_own_backup(cluster_id=self.cid, node="node-1", vmid=100, pbs_host="pbs-a.example.com",
                                    store="store1", ns="site", grp="vm/100", started_at=T0, detail="starting",
                                    request_id=rid, request_due=True)  # fmt: skip
        db.set_backup_request_task(rid, task)
        (row,) = db.open_own_backups(self.cid)
        self.assertEqual((row["request_id"], row["request_due"]), (rid, True))
        self.assertEqual(db.get_backup_request(rid)["task_id"], task)
