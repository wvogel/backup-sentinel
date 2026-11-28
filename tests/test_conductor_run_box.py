"""The dry-run box in the Run tab and on the start page (gated: database tests truncate tables)."""

import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase
from test_cluster_tabs import panel

from app import db
from app.services.conductor import observer

ROOT = Path(__file__).resolve().parents[1]
HOST = "pbs-a.example.de"


def setUpModule() -> None:
    db.init_db()


def decision(cid: int | None, kind: str, start: datetime, end: datetime, **kw) -> dict:
    return {
        "decided_at": start,
        "cluster_id": cid,
        "pbs_host": HOST,
        "store": "store-a",
        "ns": "",
        "grp": "vm/100",
        "node": "node-a",
        "kind": kind,
        "reason": "due_daily",
        "virtual_start": start,
        "virtual_end": end,
        "mode": "dry_run",
        "upid": "",
        "route_id": None,
        "aborted_at": None,
        "ended": end <= datetime.now(UTC),
        "src_host": "",
        "src_store": "",
    } | kw


class RunBoxTest(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions RESTART IDENTITY")
            conn.commit()
        observer.reset()
        self.now = datetime.now(UTC)

    def decide(self, *rows: dict) -> None:
        db.insert_conductor_decisions(list(rows))

    def test_the_box_is_in_the_run_tab_under_the_settings_and_above_the_jobs(self) -> None:
        run = panel(self.page(ADMIN), "run")
        self.assertIn('<fieldset class="dash-section rt-box" id="dryrun">', run)
        self.assertIn("<legend>Dry run</legend>", run)  # the heading sits in the border
        self.assertLess(run.index("conductor-box"), run.index('id="dryrun"'))
        self.assertLess(run.index('id="dryrun"'), run.index("jobs-box"))
        self.assertNotIn("dryrun", panel(self.page(ADMIN), "overview"))

    def test_every_role_sees_it_and_it_has_no_form(self) -> None:
        for headers in (ADMIN, VIEWER):
            box = re.search(r'<fieldset class="dash-section rt-box".*?</fieldset>', self.page(headers), re.S).group(0)
            self.assertNotIn("<form", box)
            self.assertNotIn("<button", box)
            self.assertNotIn("<a ", box)

    def test_no_box_while_nothing_is_in_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        html = self.page(ADMIN)
        self.assertNotIn('id="dryrun"', html)
        self.assertNotIn("data-run-fragment", html)
        self.assertEqual(self.client.get("/clusters/a/conductor/run-fragment", headers=VIEWER).status_code, 204)

    def test_only_the_datastores_in_dry_run_when_the_cluster_is_off(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(HOST, "store-a", mode="dry_run")
        box = re.search(r'<fieldset class="dash-section rt-box".*?</fieldset>', self.page(VIEWER), re.S).group(0)
        self.assertIn("The cluster is off; only the datastores in dry run are planned.", box)
        self.assertIn('data-lane="ds:pbs-a.example.de/store-a"', box)
        self.assertNotIn('data-lane="node:', box)

    def test_just_switched_on_says_so(self) -> None:
        box = panel(self.page(ADMIN), "run")
        self.assertIn("No decisions yet – the first round runs within a minute.", box)
        self.assertIn("At the moment Sentinel would not start anything.", box)

    def test_virtual_bars_are_hatched_real_ones_are_not(self) -> None:
        start = self.now - timedelta(hours=2)
        self.decide(decision(self.cid, "start_backup", start, start + timedelta(hours=1)))
        db.upsert_pbs_tasks(
            db.list_pbs_connections()[0]["id"],
            [
                {
                    "upid": "UPID:gc",
                    "kind": "gc",
                    "store": "store-a",
                    "ns": "",
                    "group": "",
                    "started": self.now - timedelta(hours=5),
                    "ended": self.now - timedelta(hours=4),
                    "ok": True,
                }
            ],
        )
        run = panel(self.page(ADMIN), "run")
        run = run[run.index('class="rt-chart"') : run.index('class="rt-legend"')]
        virtual = re.findall(r'<rect class="([^"]*is-virtual[^"]*)"', run)
        real = re.findall(r'<rect class="([^"]*is-real[^"]*)"', run)
        self.assertEqual(len(virtual), 2)  # one decision: a bar in its node's lane and in its datastore's
        self.assertTrue(all("is-backup" in c for c in virtual[:2]))
        self.assertTrue(any("is-gc" in c for c in real))
        self.assertTrue(all("is-real" not in c for c in virtual))
        for bar in re.findall(r'<rect class="rt-bar[^>]*data-tooltip[^>]*>', run):
            self.assertIn('tabindex="0"', bar)  # focusable, with the tooltip the app's mechanism shows

    def test_running_now_in_words(self) -> None:
        self.decide(
            decision(self.cid, "start_backup", self.now - timedelta(minutes=5), self.now + timedelta(hours=1)),
            decision(
                self.cid, "start_backup", self.now - timedelta(minutes=5), self.now + timedelta(hours=1), grp="vm/101"
            ),
            decision(self.cid, "start_sync", self.now - timedelta(minutes=5), self.now + timedelta(hours=1)),
        )
        self.assertIn("Sentinel would now be running 2 backups and 1 sync.", self.page(VIEWER))

    def test_the_table_lists_the_latest_decisions_newest_first(self) -> None:
        rows = [
            decision(
                self.cid,
                "start_backup",
                self.now - timedelta(hours=h),
                self.now - timedelta(hours=h - 1) + timedelta(minutes=5),
            )
            for h in (6, 2, 4)  # inserted out of order: ids 1, 2, 3
        ]
        self.decide(*rows)
        run = panel(self.page(ADMIN), "run")
        self.assertEqual(re.findall(r'<tr data-decision="(\d+)"', run), ["2", "3", "1"])  # 2 h, 4 h, 6 h ago
        self.assertIn("The daily backup is due.", run)

    def test_the_table_holds_at_most_30(self) -> None:
        self.decide(
            *[
                decision(
                    self.cid,
                    "start_backup",
                    self.now - timedelta(hours=20) + timedelta(minutes=i),
                    self.now + timedelta(hours=1),
                )
                for i in range(35)
            ]
        )
        run = panel(self.page(ADMIN), "run")
        self.assertEqual(len(re.findall(r'<tr data-decision="', run)), 30)

    def test_names_are_escaped_in_tooltips_labels_and_the_table(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET name = %s WHERE vmid = 100", ('x"><script>alert(1)</script>',))
            conn.commit()
        self.decide(decision(self.cid, "start_backup", self.now - timedelta(hours=2), self.now - timedelta(hours=1)))
        html = self.page(ADMIN)
        self.assertNotIn("<script>alert(1)", html)
        run = panel(html, "run")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", run)
        for attr in re.findall(r'(?:data-tooltip|aria-label)="([^"]*)"', run):
            self.assertNotIn("<", attr)

    def test_the_fragment_is_the_same_box_for_every_role(self) -> None:
        self.decide(decision(self.cid, "start_backup", self.now - timedelta(hours=2), self.now - timedelta(hours=1)))
        for headers in (ADMIN, VIEWER):
            response = self.client.get("/clusters/a/conductor/run-fragment", headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertIn('<fieldset class="dash-section rt-box"', response.text)
            self.assertIn("is-virtual", response.text)
            self.assertNotIn("<html", response.text)
        self.assertEqual(self.client.get("/clusters/none/conductor/run-fragment", headers=VIEWER).status_code, 404)

    def test_the_fragment_is_asked_by_the_page_and_only_while_the_tab_is_open(self) -> None:
        self.assertIn('data-run-fragment="/clusters/a/conductor/run-fragment"', self.page(VIEWER))
        script = (ROOT / "static/js/run-box.js").read_text()
        self.assertIn("panel.hidden", script)  # not while the tab is hidden
        self.assertIn("EVERY_MS = 60000", script)  # at most once a minute

    def test_what_the_observer_could_not_read_is_in_the_box(self) -> None:
        observer._health.down(("pbs", HOST), "PBS", "x: no Sys.Audit on /system/tasks")
        self.addCleanup(observer.reset)
        self.assertIn("no right to list its tasks: Sys.Audit is missing", panel(self.page(VIEWER), "run"))

    def test_the_navigation_marker_still_renders(self) -> None:
        self.assertIn("conductor-dry_run", self.page(VIEWER))

    def test_german(self) -> None:
        from app.i18n import set_language

        set_language("de")
        run = panel(self.page(ADMIN), "run")
        self.assertIn("<legend>Trockenlauf</legend>", run)
        self.assertIn("Im Moment würde Sentinel nichts starten.", run)
        self.assertIn("Jobs heute", run)


if __name__ == "__main__":
    unittest.main()
