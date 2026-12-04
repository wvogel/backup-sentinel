"""L1: the mark "braucht Aufmerksamkeit" of a guest whose own backup failed twice in one night or that PVE refused,
until an admin acknowledges it (audited); it is in the night summary's failed list (gated: TRUNCATEs)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, ClusterPageCase

from app import db
from app.services.conductor import backup_exec, observer, timeline_view

HOST = "pbs-a.example.de"
BERLIN = ZoneInfo("Europe/Berlin")


def setUpModule() -> None:
    db.init_db()


class AttentionMark(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        self.forget()
        self.addCleanup(self.forget)  # (own tasks left behind switch the Run tab on in later test files)
        observer.reset()
        backup_exec.reset()
        self.addCleanup(backup_exec.reset)
        db.set_conductor_cluster(self.cid, mode="active")
        db.set_conductor_datastore(HOST, "store-a", mode="active")
        self.addCleanup(db.set_conductor_datastore, HOST, "store-a", mode="off")  # (later test files expect none)
        self.now = datetime.now(UTC)
        self.night = observer.day_start(self.now, BERLIN, datetime.strptime("18:30", "%H:%M").time())

    def forget(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks RESTART IDENTITY")
            conn.commit()

    def failed(self, vmid: int, start: datetime) -> None:
        task = db.record_own_backup(cluster_id=self.cid, node="node-a", vmid=vmid, pbs_host=HOST, store="store-a",
                                    ns="", grp=f"vm/{vmid}", upid=f"UPID:node-a:{vmid}:{start.timestamp()}",
                                    started_at=start)  # fmt: skip
        db.finish_own_task(task, ended_at=start + timedelta(minutes=2), ok=False, detail="job errors: disk full")

    def test_two_failures_in_one_night_mark_the_guest_until_acknowledged(self) -> None:
        # both inside tonight and before now, at any time of day (also in the night's first minutes)
        since = self.now - self.night
        self.failed(100, self.night + since / 4)
        self.assertEqual(timeline_view.attention_guests(self.cid, self.now), {})  # one failure: not yet
        self.failed(100, self.night + since / 2)
        marked = timeline_view.attention_guests(self.cid, self.now)
        self.assertIn("failed twice", marked[100])
        self.assertIn('class="conductor-attention"', self.page(ADMIN))
        fragment = self.client.get(f"/clusters/a/vms/{self.ids[100]}/backup-settings", headers=ADMIN).text
        self.assertIn("/clusters/a/conductor/guest/100/acknowledge", fragment)
        night = timeline_view.load_night_detail(self.cid, db.get_conductor_cluster(self.cid), self.now)
        (row,) = [g for g in night["failed"] if g["vmid"] == 100]
        self.assertTrue(row["attention"])
        self.assertIn("needs attention", row["reason"])
        audited = self.audited()
        response = self.writer().post("/clusters/a/conductor/guest/100/acknowledge", data={"vm_id": self.ids[100]},
                                      headers=ADMIN)  # fmt: skip
        self.assertEqual(response.status_code, 303)
        self.assertIn(f"?vm={self.ids[100]}", response.headers["location"])
        self.assertEqual(timeline_view.attention_guests(self.cid, self.now), {})
        self.assertEqual(self.audited(), audited + 1)
        self.assertNotIn('class="conductor-attention"', self.page(ADMIN))
        self.assertEqual(self.writer().post("/clusters/a/conductor/guest/999/acknowledge", headers=ADMIN).status_code,
                         404)  # fmt: skip

    def audited(self) -> int:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM settings_audit_log WHERE key = 'conductor.attention_acknowledged'")
            return cur.fetchone()["n"]

    def writer(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import auth, routes_conductor_backup

        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(routes_conductor_backup.router)
        return TestClient(app, follow_redirects=False)

    def test_a_refused_guest_is_marked_and_failed_in_the_summary(self) -> None:
        backup_exec._guest_refused[(self.cid, 100)] = (self.now + timedelta(hours=2), "HTTP 400: storage: bad")
        self.assertIn("storage: bad", timeline_view.attention_guests(self.cid, self.now)[100])
        night = timeline_view.load_night_detail(self.cid, db.get_conductor_cluster(self.cid), self.now)
        self.assertIn(100, [g["vmid"] for g in night["failed"]])
        self.assertNotIn(100, [g["vmid"] for g in night["open"]])

    def test_daytime_failures_and_other_modes_mark_nothing(self) -> None:
        end = observer.night_end_after(self.night, BERLIN, datetime.strptime("07:00", "%H:%M").time())
        if end + timedelta(minutes=10) <= self.now:  # a day run of an hourly guest: never the night's
            self.failed(100, end + timedelta(minutes=1))
            self.failed(100, end + timedelta(minutes=5))
            self.assertEqual(timeline_view.attention_guests(self.cid, self.now), {})
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.assertEqual(timeline_view.attention_guests(self.cid, self.now), {})
