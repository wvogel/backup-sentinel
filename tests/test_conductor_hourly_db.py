"""The hourly cadence against the database (stage 3, D1): the night summary counts the night only, the day gets a
line of its own, a guest without any hourly run in the whole window is announced once (gated: TRUNCATEs)."""

import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import conductor_factories as f
from conductor_page_fixture import ADMIN, ClusterPageCase

from app import db
from app.services.conductor import backup_exec, observer, timeline_view

HOST = "pbs-a.example.de"
BERLIN = ZoneInfo("Europe/Berlin")


def local(day: int, hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(2026, 12, day, h, m, tzinfo=BERLIN).astimezone(UTC)


def setUpModule() -> None:
    db.init_db()


class HourlyNightAndDay(ClusterPageCase):
    """Cluster `a`: 100 hourly every 2 h (nightly on), 103 daily; the night window 18:30-07:00."""

    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks RESTART IDENTITY")
            conn.commit()
        observer.reset()
        db.set_conductor_cluster(self.cid, mode="active", night_end="07:00")
        db.upsert_guest_conductor(self.ids[100], c_cadence="hourly", c_hourly_every=2)

    def own(self, vmid: int, start: datetime, ok: bool | None, minutes: int = 5) -> None:
        task = db.record_own_backup(cluster_id=self.cid, node="node-a", vmid=vmid, pbs_host=HOST, store="store-a",
                                    ns="", grp=f"vm/{vmid}", upid=f"UPID:node-a:{vmid}:{start:%H%M}",
                                    started_at=start)  # fmt: skip
        db.finish_own_task(task, ended_at=start + timedelta(minutes=minutes), ok=ok,
                           detail="" if ok else "job errors")  # fmt: skip

    def test_the_night_counts_the_night_only_and_the_day_has_its_own_line(self) -> None:
        now = local(1, "12:00")  # Tuesday noon; slots 07, 09, 11 so far
        self.own(100, local(1, "07:01"), True)  # slot 07: done
        self.own(100, local(1, "09:01"), False)  # slot 09: failed; slot 11: nothing
        settings = db.get_conductor_cluster(self.cid)
        detail = timeline_view.load_night_detail(self.cid, settings, now)
        self.assertEqual(detail["day"], {"due": 3, "done": 1, "failed": 1})
        # the night (Monday 18:30 - Tuesday 07:00): 100 (nightly) and 103 were due and are open - the daytime runs
        # count for nothing there
        self.assertEqual({g["vmid"] for g in detail["open"]}, {100, 103})
        self.assertEqual(detail["counts"]["done"], 0)
        self.assertEqual(detail["failed"], [])
        self.assertIn("1 of 3 hourly runs backed up, 1 failed", timeline_view.day_text(detail["day"]))

    def test_without_nightly_the_hourly_guest_has_no_night(self) -> None:
        db.upsert_guest_conductor(self.ids[100], c_hourly_nightly=False)
        detail = timeline_view.load_night_detail(self.cid, db.get_conductor_cluster(self.cid), local(1, "12:00"))
        self.assertNotIn(100, {g["vmid"] for g in detail["open"]})

    def test_no_day_line_without_an_hourly_guest_or_before_the_window(self) -> None:
        settings = db.get_conductor_cluster(self.cid)
        self.assertIsNone(timeline_view.load_night_detail(self.cid, settings, local(1, "06:00"))["day"])
        db.upsert_guest_conductor(self.ids[100], c_cadence="daily")
        self.assertIsNone(timeline_view.load_night_detail(self.cid, settings, local(1, "12:00"))["day"])

    def test_the_run_box_shows_the_day_line(self) -> None:
        db.set_conductor_datastore(HOST, "store-a", mode="active")
        with mock.patch.object(timeline_view, "datetime", wraps=datetime) as fake:
            fake.now.return_value = local(1, "12:00")
            response = self.client.get("/clusters/a/conductor/run-fragment", headers=ADMIN)
        self.assertEqual(response.status_code, 200)
        self.assertIn("hourly runs backed up", response.text)

    # --- the whole window without a run: announced once per guest and day ---

    def obs(self, snaps=None):
        g = f.guest(100, cluster_id=self.cid, cadence="hourly")
        cluster = replace(f.cluster(self.cid), mode="active")
        return SimpleNamespace(state=f.state([g], clusters=[cluster], snaps=snaps or {})), g

    def test_no_hourly_run_in_the_whole_window_is_announced_once(self) -> None:
        sent = []
        with mock.patch.object(backup_exec, "_notify", lambda k, s, d="", **p: sent.append((k, s, d))):
            obs, _g = self.obs()
            backup_exec._notify_hourly_missed(obs, local(1, "18:00"), {self.cid: "pve-berlin"})
            self.assertEqual(sent, [])  # the window is still open: a skipped slot is never announced
            backup_exec._notify_hourly_missed(obs, local(1, "19:05"), {self.cid: "pve-berlin"})
            self.assertEqual(sent, [("hourly_missed", "pve-berlin/100", "2026-12-01")])
            backup_exec._notify_hourly_missed(obs, local(1, "19:30"), {self.cid: "pve-berlin"})
            self.assertEqual(len(sent), 1)  # the window is judged once
            sent.clear()
            db.set_conductor_cluster(self.cid, hourly_judged_for=None)
            ok, g = self.obs()
            ok, _ = self.obs({g.target: (f.snap(local(1, "13:10")),)})
            backup_exec._notify_hourly_missed(ok, local(1, "19:05"), {self.cid: "pve-berlin"})
            self.assertEqual(sent, [])  # one run in the window is enough

    def test_an_active_clusters_form_posts_no_mode(self) -> None:
        """Else "aus" was preselected and saving the window (or anything) was refused: "hand it back first"."""
        from test_cluster_tabs import panel

        run = panel(self.page(ADMIN), "run-settings")
        form = run[run.index('action="/clusters/a/conductor/cluster"') :]
        form = form[: form.index("</form>")]
        self.assertNotIn('name="mode"', form)
        self.assertIn("<option selected>active</option>", form)
        self.assertIn('name="hourly_start"', form)
