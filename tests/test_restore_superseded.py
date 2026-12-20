"""Deleting restore runs that a later green run of the same guest in the same month superseded.

Database tests: they truncate tables, so they only run with BSENTINEL_DB_TESTS=1.
"""

import os
import unittest
from datetime import UTC, datetime

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db, db_restore


def setUpModule() -> None:
    db.init_db()


class SupersededRunsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            cur.execute("DELETE FROM app_settings WHERE key = 'restore_server.auto_discard_superseded'")
            conn.commit()
        db.create_cluster("Test", "test", "https://pve.example:8006", "secret")
        cid = db.get_cluster_by_slug("test")["id"]
        vms = [
            {"node_name": "pve1", "vmid": v, "name": n, "backup_kind": "daily", "last_backup_at": None}
            for v, n in ((100, "a"), (101, "b"))
        ]
        db.sync_cluster_inventory(cid, [{"name": "pve1", "status": "online"}], vms)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM vms WHERE cluster_id = %s ORDER BY vmid", (cid,))
            self.a, self.b = (r["id"] for r in cur.fetchall())

    def _run(self, vm_id: int, result: str, day: int, month: int = 12) -> int:
        """A finished run of that result on the given day (noon UTC)."""
        run_id = db_restore.create_run(vm_id, trigger="scheduled")
        db_restore.record_run_result(run_id, vm_id, result, duration_seconds=600)
        at = datetime(2026, month, day, 12, 0, tzinfo=UTC)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE restore_runs SET started_at = %s, finished_at = %s WHERE id = %s", (at, at, run_id))
            conn.commit()
        return run_id

    def _left(self) -> set[int]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM restore_runs")
            return {r["id"] for r in cur.fetchall()}

    def _tests(self) -> int:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM restore_tests")
            return cur.fetchone()["n"]

    def test_only_runs_before_a_green_run_of_the_same_guest_and_month_are_superseded(self) -> None:
        old = self._run(self.a, "failed", 28, month=11)  # the month before: stays
        failed = self._run(self.a, "failed", 3)
        limited = self._run(self.a, "limited", 4)
        cancelled = self._run(self.a, "cancelled", 5)
        green = self._run(self.a, "passed", 6)
        after = self._run(self.a, "failed", 7)  # after the green run: stays
        other = self._run(self.b, "failed", 3)  # another guest without a green run: stays
        self.assertEqual(db_restore.superseded_run_ids(), {failed, limited, cancelled})

        # one at a time: a run that is not superseded is never deleted
        self.assertEqual(db_restore.discard_superseded(run_id=green), [])
        self.assertEqual(db_restore.discard_superseded(run_id=after), [])
        self.assertEqual([g["id"] for g in db_restore.discard_superseded(run_id=failed)], [failed])
        self.assertEqual(self._tests(), 2)  # the limited and the green run each wrote a test record

        # all at once; the partly passed run's test record goes with it
        self.assertEqual({g["id"] for g in db_restore.discard_superseded()}, {limited, cancelled})
        self.assertEqual(self._left(), {old, green, after, other})
        self.assertEqual(self._tests(), 1)

    def test_with_the_setting_on_a_green_run_takes_the_guests_superseded_runs_with_it(self) -> None:
        now = datetime.now(UTC)
        day = max(1, now.day - 1) if now.day > 1 else 1
        failed = self._run(self.a, "failed", day, month=now.month)
        with db.connect() as conn, conn.cursor() as cur:  # into the current year too
            cur.execute(
                "UPDATE restore_runs SET started_at = %s, finished_at = %s WHERE id = %s",
                (now.replace(day=1, hour=0, minute=0), now.replace(day=1, hour=0, minute=1), failed),
            )
            conn.commit()
        other = self._run(self.b, "failed", 3)

        green = db_restore.create_run(self.a, trigger="scheduled")
        db_restore.record_run_result(green, self.a, "passed", duration_seconds=600)
        self.assertEqual(self._left(), {failed, other, green})  # setting off: nothing happens by itself

        db_restore.set_auto_discard_superseded(True)
        self.assertTrue(db_restore.auto_discard_superseded())
        green2 = db_restore.create_run(self.a, trigger="scheduled")
        db_restore.record_run_result(green2, self.a, "passed", duration_seconds=600)
        self.assertEqual(self._left(), {other, green, green2})
        db_restore.set_auto_discard_superseded(False)

    def test_a_green_run_repeated_later_in_the_month_goes_by_hand_only(self) -> None:
        """Listed apart, deleted as the one run named, never with "all" and never automatically."""
        first = self._run(self.a, "passed", 3)
        last = self._run(self.a, "passed", 9)
        self.assertEqual(db_restore.superseded_run_ids(), set())
        self.assertEqual(db_restore.repeated_passed_run_ids(), {first})
        self.assertEqual(db_restore.discard_superseded(), [])  # "all" leaves it
        self.assertEqual(db_restore.discard_superseded(vm_id=self.a, passed_too=True), [])  # only a named run
        self.assertEqual(db_restore.discard_superseded(run_id=last, passed_too=True), [])  # the latest stays
        self.assertEqual([g["id"] for g in db_restore.discard_superseded(run_id=first, passed_too=True)], [first])
        self.assertEqual(self._left(), {last})


class SupersededRoutesAreAdminOnly(unittest.TestCase):
    def test_deleting_runs_and_the_automatic_switch_need_admin(self) -> None:
        from app.web.auth import required_role

        for path in ("/restore/runs/7/discard", "/restore/superseded/discard", "/restore/superseded/auto"):
            self.assertEqual(required_role("POST", path), "admin", path)
