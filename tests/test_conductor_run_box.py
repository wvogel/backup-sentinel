"""The dry-run box in the Run tab and on the start page (gated: database tests truncate tables)."""

import html
import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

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
        "src_ns": "",
    } | kw


class RunBoxTest(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks RESTART IDENTITY")
            conn.commit()
        observer.reset()
        self.now = datetime.now(UTC)

    def decide(self, *rows: dict) -> None:
        db.insert_conductor_decisions(list(rows))

    def box(self, headers: dict = ADMIN) -> str:
        """The box as the Run tab loads it."""
        response = self.client.get("/clusters/a/conductor/run-fragment", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_the_run_tab_has_a_placeholder_under_the_switch(self) -> None:
        html = self.page(ADMIN)
        run = panel(html, "run")
        self.assertIn('<fieldset class="dash-section rt-box" id="dryrun">', run)
        self.assertIn("<legend>Dry run</legend>", run)  # the heading sits in the border
        self.assertIn("Loading the dry run", run)
        self.assertLess(run.index('class="sw-row'), run.index('id="dryrun"'))
        for key in ("overview", "run-settings", "run-readiness", "run-jobs"):
            self.assertNotIn('id="dryrun"', panel(html, key))

    def test_the_page_itself_carries_no_chart_and_makes_no_timeline_query(self) -> None:
        self.decide(decision(self.cid, "start_backup", self.now - timedelta(hours=2), self.now - timedelta(hours=1)))
        with mock.patch("app.services.conductor.dryrun.timeline", side_effect=AssertionError("timeline")):
            html = self.page(ADMIN)
        for needle in ("rt-chart", "rt-bar", "rt-table", "rt-svg"):
            self.assertNotIn(needle, html)

    def test_every_role_sees_it_and_it_has_no_form(self) -> None:
        for headers in (ADMIN, VIEWER):
            self.assertIn("data-run-fragment", self.page(headers))
            # the operator's switch (status line, its buttons and dialogs) sits in front of the headline: the
            # chart and the tables carry no form and no button of their own, except the zoom toolbar's (type
            # button: they change the view only, nothing is sent)
            box = re.sub(r'<div class="sw-line.*?(?=<p class="rt-headline")', "", self.box(headers), flags=re.S)
            self.assertNotIn("<form", box)
            buttons = re.findall(r"<button[^>]*>", box)
            self.assertEqual(len(buttons), 6)  # 6 h, 24 h, 36 h, 7 d, −, +
            for button in buttons:
                self.assertIn('type="button"', button)
                self.assertRegex(button, r"data-rt-(span|zoom)=")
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
        self.assertIn("data-run-fragment", self.page(VIEWER))  # the Run tab offers it
        box = self.box(VIEWER)
        self.assertIn("The cluster is off; only the datastores in dry run are planned.", box)
        self.assertIn('data-lane="ds:pbs-a.example.de/store-a"', box)
        self.assertNotIn('data-lane="node:', box)

    def test_just_switched_on_says_so(self) -> None:
        box = self.box()
        self.assertIn("No decisions yet – the first round runs within a minute.", box)
        self.assertIn("At the moment Backup Sentinel would not start anything.", box)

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
        run = self.box()
        run = run[run.index('class="rt-chart"') : run.index('class="rt-legend"')]
        virtual = re.findall(r'<rect class="([^"]*is-virtual[^"]*)"', run)
        real = re.findall(r'<rect class="([^"]*is-real[^"]*)"', run)
        self.assertEqual(len(virtual), 2)  # one decision: a bar in its node's lane and in its datastore's
        self.assertTrue(all("is-backup" in c for c in virtual[:2]))
        self.assertTrue(any("is-gc" in c for c in real))
        self.assertTrue(all("is-real" not in c for c in virtual))
        for bar in re.findall(r'<rect class="rt-bar[^>]*data-tooltip[^>]*>', run):
            self.assertIn("data-tooltip", bar)  # the app's tooltip mechanism; the script makes them focusable

    def test_running_now_in_words(self) -> None:
        self.decide(
            decision(self.cid, "start_backup", self.now - timedelta(minutes=5), self.now + timedelta(hours=1)),
            decision(
                self.cid, "start_backup", self.now - timedelta(minutes=5), self.now + timedelta(hours=1), grp="vm/101"
            ),
            decision(self.cid, "start_sync", self.now - timedelta(minutes=5), self.now + timedelta(hours=1)),
        )
        self.assertIn("Backup Sentinel would now be running 2 backups and 1 sync.", self.box(VIEWER))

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
        run = self.box()
        self.assertEqual(re.findall(r'<tr data-decision="(\d+)"', run), ["2", "3", "1"])  # 2 h, 4 h, 6 h ago
        self.assertIn("The daily backup is due.", run)

    def test_the_table_holds_every_row_of_the_window(self) -> None:
        self.decide(
            *[
                decision(
                    self.cid,
                    "start_backup",
                    self.now - timedelta(hours=20) + timedelta(minutes=i),
                    self.now + timedelta(hours=1),
                )
                for i in range(105)
            ]
        )
        run = self.box()
        self.assertEqual(len(re.findall(r'<tr data-decision="', run)), 105)  # the filter covers every row
        self.assertNotIn("Older entries not shown", run)
        self.assertEqual(len(re.findall(r'<tr data-decision="[^>]*hidden>', run)), 85)  # 20 on a page, the pager turns
        self.assertIn('data-rt-pages="6"', run)

    def test_the_table_offers_a_filter_for_actions_and_places_from_its_own_rows(self) -> None:
        self.decide(
            decision(self.cid, "start_backup", self.now - timedelta(hours=3), self.now - timedelta(hours=2)),
            decision(self.cid, "start_verify", self.now - timedelta(hours=2), self.now - timedelta(hours=1)),
        )
        run = self.box()
        head = re.search(r'<table class="rt-table rt-rows">\s*<thead>.*?</thead>', run, re.S).group(0)
        # The heads are the buttons; the funnel shows only once something is chosen.
        self.assertRegex(
            head,
            r'<button type="button" class="rt-cf" data-rt-cf="kinds" popovertarget="rt-cf-kinds">Action<svg class="rt-cf-on"',
        )
        self.assertRegex(
            head,
            r'<button type="button" class="rt-cf" data-rt-cf="places" popovertarget="rt-cf-places">Place<svg class="rt-cf-on"',
        )
        self.assertEqual(len(re.findall(r'<div class="col-filter-menu rt-cf-menu" id="rt-cf-\w+" popover ', head)), 2)
        kinds = re.findall(
            r'<label class="rt-cf-item"><input type="checkbox" data-rt-kind="(\w+)"><span class="rt-kind.*?<span>([^<]+)</span></label>',
            head,
            re.S,
        )
        self.assertEqual(sorted(kinds), [("backup", "Backup"), ("verify", "Verify")])  # symbol and text, each once
        places = re.findall(r'<input type="checkbox" data-rt-place value="([^"]+)"><span>([^<]+)</span>', head)
        self.assertTrue(all(value == text for value, text in places))
        places = [value for value, _text in places]
        self.assertEqual(places, sorted(places, key=str.casefold))
        rows = re.findall(
            r'<tr data-decision="\d+"[^>]*data-kind="(\w+)".*?<td class="rt-where">([^<]*)</td>', run, re.S
        )
        self.assertEqual(sorted(k for k, _p in rows), ["backup", "verify"])
        named = {p.strip() for _k, cell in rows for p in cell.split(" → ")}
        self.assertEqual(named, set(places))  # exactly the places the rows name
        self.assertIn('data-rt-per="20"', run)
        self.assertIn('class="muted rt-filter-none" hidden', run)
        script = (ROOT / "static/js/run-box.js").read_text()
        for needle in (
            '"bsentinel.rt-filter:" + (host.dataset.runFragment || "")',  # kept per cluster: survives a reload
            "localStorage.setItem(FILTER_KEY",
            "placesOf(row).some((p) => places.has(p))",  # several places: either end of a sync
            "Math.ceil(shown.length / per)",  # the pages are counted over what is left
            "filter((k) => filter.kinds.has(k))",  # only what the table offers now is applied
            'head.classList.toggle("active"',  # the funnel at the head
        ):
            self.assertIn(needle, script)

    def test_a_table_with_one_action_and_one_place_has_no_filter(self) -> None:
        self.decide(decision(self.cid, "start_gc", self.now - timedelta(hours=3), self.now - timedelta(hours=2)))
        run = self.box()
        self.assertIn('<table class="rt-table rt-rows"', run)
        self.assertNotIn('rt-filter"', run)

    def test_names_are_escaped_in_tooltips_labels_and_the_table(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET name = %s WHERE vmid = 100", ('x"><script>alert(1)</script>',))
            conn.commit()
        self.decide(decision(self.cid, "start_backup", self.now - timedelta(hours=2), self.now - timedelta(hours=1)))
        html = self.page(ADMIN) + self.box()
        self.assertNotIn("<script>alert(1)", html)
        run = self.box()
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
        refresh = script[script.index("async function refresh") :]
        self.assertLess(refresh.index("last = Date.now()"), refresh.index("await fetch"))  # also after a failure
        self.assertIn("response.status === 204", script)  # only 204 empties the box

    def test_one_tab_stop_and_the_text_of_a_bar_once(self) -> None:
        self.decide(decision(self.cid, "start_backup", self.now - timedelta(hours=2), self.now - timedelta(hours=1)))
        html = self.box()
        chart = html[html.index('class="rt-chart"') : html.index('class="rt-legend"')]
        bars = re.findall(r"<(?:rect|line) class=\"rt-bar[^>]*>", chart)
        self.assertTrue(bars)
        for bar in bars:
            self.assertNotIn("tabindex", bar)  # the script gives exactly one bar tabindex 0
            self.assertNotIn("aria-label", bar)  # derived from data-tooltip there
            self.assertIn("data-tooltip", bar)
        self.assertNotIn('role="presentation"', html)
        self.assertIn('role="group" aria-label="node-a: Backup Sentinel"', html)
        script = (ROOT / "static/js/run-box.js").read_text()
        for needle in (
            "ArrowLeft",
            "ArrowRight",
            "ArrowUp",
            "ArrowDown",
            "Home",
            "End",
            "tabIndex = b === bar ? 0 : -1",
        ):
            self.assertIn(needle, script)

    def test_the_legend_is_not_part_of_the_chart(self) -> None:
        html = self.box()
        legend = html[html.index('class="rt-legend"') :]
        self.assertNotIn('class="rt-bar', legend)  # the keyboard script selects .rt-lane .rt-bar only
        swatches = re.findall(r"<rect[^>]*rt-swatch[^>]*>", legend)
        self.assertGreaterEqual(len(swatches), 8)
        for swatch in swatches:
            self.assertIn('aria-hidden="true"', swatch)
            self.assertNotIn("tabindex", swatch)
            self.assertNotIn("role=", swatch)
        script = (ROOT / "static/js/run-box.js").read_text()
        self.assertNotIn('querySelectorAll(".rt-bar")', script.replace('svg.querySelectorAll(".rt-bar")', ""))
        self.assertNotIn('closest(".rt-bar")', script)

    def test_the_placeholder_says_when_it_cannot_load_and_needs_js(self) -> None:
        page = self.page(ADMIN)
        self.assertIn('data-failed="The dry run could not be loaded. Trying again in a minute."', page)
        self.assertIn('<noscript><p class="muted">The dry run needs JavaScript.</p></noscript>', page)
        script = (ROOT / "static/js/run-box.js").read_text()
        self.assertIn("dataset.failed", script)
        self.assertIn("!loaded", script)  # a failed refresh keeps the old content
        from app.i18n import set_language

        set_language("de")
        self.assertIn("Der Dry-Run konnte nicht geladen werden. Neuer Versuch in einer Minute.", self.page(ADMIN))
        self.assertIn("Für den Dry-Run wird JavaScript benötigt.", self.page(ADMIN))

    def test_grid_lines_are_drawn_once_and_used_by_every_row(self) -> None:
        html = self.box()
        self.assertEqual(html.count('id="rt-grid"'), 1)
        self.assertEqual(html.count('class="rt-grid'), 12)  # one per tick, not per row
        self.assertGreater(html.count('<use href="#rt-grid"/>'), 4)

    def test_the_real_jobs_are_listed_as_text(self) -> None:
        db.upsert_pbs_tasks(
            db.list_pbs_connections()[0]["id"],
            [
                {"upid": f"UPID:{i}", "kind": "backup", "store": "store-a", "ns": "", "group": "vm/100",
                 "started": self.now - timedelta(hours=1, minutes=i), "ended": self.now - timedelta(minutes=i), "ok": i != 1}
                for i in range(1, 4)
            ]
            + [{"upid": "UPID:x", "kind": "mystery", "store": "store-a", "ns": "", "group": "", "started": self.now - timedelta(hours=5),
                "ended": self.now - timedelta(hours=4), "ok": True}],
        )  # fmt: skip
        html = self.box()
        details = re.search(r'<table class="rt-table rt-rows">.*?</table>', html, re.S).group(0)
        self.assertEqual(len(re.findall(r'<tr data-mode="real"', details)), 4)  # one table: beside the decisions
        self.assertNotIn("rt-jobs", html)
        self.assertIn("failed", details)
        self.assertIn("Other", details)  # an unknown task kind has a word of its own
        self.assertNotIn("conductor.rt_kind_", html)
        self.assertNotIn("<details", html)  # nothing folded away

    def test_what_the_observer_could_not_read_is_in_the_box(self) -> None:
        observer._health.down(("pbs", HOST), "PBS", "x: no Sys.Audit on /system/tasks")
        self.addCleanup(observer.reset)
        self.assertIn("no right to list its tasks: Sys.Audit is missing", self.box(VIEWER))

    def test_the_navigation_marker_still_renders(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:  # a stop another test left would be the marker instead
            cur.execute("TRUNCATE conductor_switches")
            conn.commit()
        self.assertIn("conductor-dry_run", self.page(VIEWER))

    def test_german(self) -> None:
        from app.i18n import set_language

        set_language("de")
        run = self.box()
        self.assertIn("<legend>Dry-Run <span", run)
        self.assertIn("Im Moment würde Backup Sentinel nichts starten.", run)
        self.assertIn("Jobs heute", run)

    # --- a datastore in active: what Backup Sentinel really did ---

    def activate(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(HOST, "store-a", mode="active")

    def own_task(self, kind: str, start: datetime, end: datetime | None, **kw) -> int:
        return db.record_own_task(
            pbs_host=HOST, store="store-a", kind=kind, started_at=start, ended_at=end, ok=kw.pop("ok", True), **kw
        )

    def test_the_box_is_served_for_a_cluster_whose_only_switch_is_an_active_datastore(self) -> None:
        self.activate()
        for headers in (ADMIN, VIEWER):  # the Run tab offers it, and everybody sees it
            self.assertIn("data-run-fragment", self.page(headers))
            box = self.box(headers)
            self.assertIn("<legend>Activity <span", box)
            self.assertIn("Backup Sentinel is not running anything at the moment.", box)
            self.assertNotIn("rt-chip is-active", box)  # Backup Sentinel conducting is the norm: no chip says so
            self.assertNotIn(">active</span>", box)
            self.assertNotIn('data-lane="node:', box)
            lane = box[
                box.index('data-lane="ds:pbs-a.example.de/store-a"') : box.index(
                    'data-lane="ds:pbs-a.example.de/store-b"'
                )
            ]
            self.assertNotIn("is-virtual", lane)  # no hatched row on an active lane
            self.assertEqual(lane.count("rt-caption"), 1)

    def test_an_own_gc_is_drawn_once_even_when_the_history_has_it_too(self) -> None:
        self.activate()
        start = self.now - timedelta(hours=3)
        upid = "UPID:pbs:0001:0002:0003:garbage_collection:store-a:root@pam!tok:"
        self.own_task("gc", start, start + timedelta(hours=1), upid=upid)
        db.upsert_pbs_tasks(
            db.list_pbs_connections()[0]["id"],
            [{"upid": upid, "kind": "gc", "store": "store-a", "ns": "", "group": "", "started": start,
              "ended": start + timedelta(hours=1), "ok": True}],
        )  # fmt: skip
        run = self.box()
        chart = run[run.index('class="rt-chart"') : run.index('class="rt-legend"')]
        self.assertEqual(len(re.findall(r'<rect class="rt-bar[^"]*is-gc', chart)), 1)
        self.assertIn("is-own", chart)
        # Backup Sentinel is the norm: no S beside the bar, no "started by Backup Sentinel" in its text or the legend
        self.assertNotIn(">S</text>", chart)
        self.assertNotIn("Started by Backup Sentinel", chart)
        self.assertNotIn("started by Backup Sentinel", run)
        self.assertNotIn("is-foreign", chart)

    def test_the_decision_list_shows_results_and_held_actions(self) -> None:
        self.activate()
        start = self.now - timedelta(hours=2)
        task = self.own_task("verify", start, start + timedelta(minutes=10), ok=False, detail="refused: boom")
        row = decision(None, "start_verify", start, start, mode="active", task_id=task)
        held = decision(None, "prune", self.now - timedelta(minutes=5), self.now - timedelta(minutes=5), mode="active",
                        reason="gc_running", grp="")  # fmt: skip
        self.decide(row, held)
        box = self.box()
        self.assertIn("failed – refused: boom", box)
        self.assertIn("not carried out", box)
        self.assertIn("garbage collection", box)
        self.assertIn('data-mode="active"', box)

    def test_the_dashboard_line_names_what_sentinel_really_runs(self) -> None:
        self.activate()
        self.own_task("verify", self.now - timedelta(minutes=5), None, ok=None)
        from app.services.conductor import timeline_view

        self.assertEqual(timeline_view.lines_by_cluster(self.now), {self.cid: "1 verify is running right now."})

    def test_the_dashboard_line_of_an_active_cluster_with_its_datastore_in_dry_run(self) -> None:
        # The cluster's backups are real, the datastore's duties a dry run: the line says which is which.
        from app.services.conductor import timeline_view

        db.set_conductor_cluster(self.cid, mode="active")
        db.set_conductor_datastore(HOST, "store-a", mode="dry_run")
        db.record_own_backup(cluster_id=self.cid, node="pve-node-1", vmid=100, pbs_host=HOST, store="store-a",
                             ns="", grp="vm/100", upid="UPID:pve-node-1:x", started_at=self.now - timedelta(minutes=3))  # fmt: skip
        self.decide(decision(None, "start_verify", self.now - timedelta(minutes=5), self.now + timedelta(hours=1)))
        line = timeline_view.lines_by_cluster(self.now)[self.cid]
        self.assertEqual(line, "1 backup is running right now. Dry run: Backup Sentinel would now be running 1 verify.")
        box = self.box()
        self.assertIn("1 backup is running right now.", box)
        # the reverse: the cluster in dry run, its datastore active with an own verifyning
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_decisions, conductor_tasks RESTART IDENTITY")
            conn.commit()
        db.set_conductor_cluster(self.cid, mode="dry_run")
        db.set_conductor_datastore(HOST, "store-a", mode="active")
        self.own_task("verify", self.now - timedelta(minutes=5), None, ok=None)
        self.decide(decision(self.cid, "start_backup", self.now - timedelta(minutes=5), self.now + timedelta(hours=1)))
        self.assertEqual(
            timeline_view.lines_by_cluster(self.now)[self.cid],
            "1 verify is running right now. Dry run: Backup Sentinel would now be running 1 backup.",
        )

    def test_an_active_cluster_shows_its_night_in_one_line(self) -> None:
        from app.services.conductor import timeline_view

        db.set_conductor_cluster(self.cid, mode="active")
        settings = db.get_conductor_cluster(self.cid)
        # 23:00 local of the last evening: inside a backup night whatever the time of day the test runs at
        local = self.now.astimezone(ZoneInfo("Europe/Berlin")).replace(hour=23, minute=0, second=0, microsecond=0)
        at = (local if local <= self.now else local - timedelta(days=1)).astimezone(UTC)
        night = timeline_view.load_night(self.cid, settings, at)
        self.assertIsNotNone(night)
        due = night["due"]
        self.assertEqual(night, {"due": due, "done": 0, "running": 0, "open": due, "failed": 0})
        db.record_own_backup(cluster_id=self.cid, node="pve-node-1", vmid=990, pbs_host=HOST, store="store-a",
                             ns="", grp="vm/990", upid="UPID:a", started_at=at - timedelta(minutes=1))  # fmt: skip
        night = timeline_view.load_night(self.cid, settings, at)
        self.assertEqual((night["due"], night["running"]), (due + 1, 1))
        detail = timeline_view.load_night_detail(self.cid, settings, self.now)
        self.assertIn(
            timeline_view.night_text(detail["counts"], detail["span"], ZoneInfo(timeline_view.DEFAULT_TIMEZONE)),
            html.unescape(self.box()),
        )
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.assertIsNone(timeline_view.load_night(self.cid, db.get_conductor_cluster(self.cid), self.now))

    def test_a_dry_run_datastore_still_draws_hatched_bars(self) -> None:
        db.set_conductor_datastore(HOST, "store-a", mode="dry_run")
        start = self.now - timedelta(hours=1)
        self.decide(decision(None, "start_gc", start, start + timedelta(hours=1), grp=""))
        run = self.box()
        self.assertIn("is-virtual", run)
        self.assertIn("<legend>Dry run <span", run)
        self.assertNotIn("rt-chip is-active", run)

    # --- fix round 1: no row twice, queries bounded ---

    def history(self, kind: str, at: datetime, group: str = "vm/100", upid: str = "") -> None:
        db.upsert_pbs_tasks(
            db.list_pbs_connections()[0]["id"],
            [{"upid": upid or f"UPID:h:{kind}:{at.timestamp()}", "kind": kind, "store": "store-a", "ns": "", "group": group,
              "started": at, "ended": at + timedelta(seconds=5), "ok": True}],
        )  # fmt: skip

    def chart(self) -> str:
        run = self.box()
        return run[run.index('class="rt-chart"') : run.index('class="rt-legend"')]

    def ticks_of(self, chart: str, kind: str) -> int:
        """Prunes drawn: a tick counts 1, an aggregated tick its number (its tooltip says "N prunes carried out")."""
        total = 0
        for tag in re.findall(rf'<line class="rt-bar[^"]*is-{kind}[^"]*is-tick[^>]*>', chart):
            counted = re.search(r'data-tooltip="(\d+) prunes carried out', tag)
            total += int(counted.group(1)) if counted else 1
        return total

    def test_an_own_prune_is_not_drawn_again_from_the_pbs_history_row_of_the_same_action(self) -> None:
        self.activate()
        at = self.now - timedelta(hours=2)
        self.own_task("prune", at, at, grp="vm/100")
        self.history("prune", at + timedelta(seconds=20))
        self.assertEqual(self.ticks_of(self.chart(), "prune"), 1)

    def test_two_prunes_of_one_group_minutes_apart_are_two_ticks(self) -> None:
        self.activate()
        at = self.now - timedelta(hours=2)
        for minutes in (0, 7):
            self.own_task("prune", at + timedelta(minutes=minutes), at + timedelta(minutes=minutes), grp="vm/100")
            self.history("prune", at + timedelta(minutes=minutes, seconds=10))
        self.assertEqual(self.ticks_of(self.chart(), "prune"), 2)

    def test_an_own_start_of_unknown_outcome_and_its_pbs_row_are_one_bar(self) -> None:
        self.activate()
        at = self.now - timedelta(hours=2)
        self.own_task("verify", at, at, ok=None, grp="vm/100", detail="outcome unknown")
        self.history("verify", at + timedelta(seconds=30))
        chart = self.chart()
        self.assertEqual(len(re.findall(r'<rect class="rt-bar[^"]*is-verify', chart)), 1)
        self.assertIn("is-own", chart)

    def test_a_decision_still_shown_knows_the_result_of_a_task_that_ended_before_the_window(self) -> None:
        # Seen live (v4.8.3): a verify estimated at an hour ended OK after ten minutes; a day later its decision
        # was still listed (by its estimated end) and read "carried out - result not recorded".
        self.activate()
        start = self.now - timedelta(hours=24, minutes=30)
        task = self.own_task("verify", start, start + timedelta(minutes=10), grp="vm/100")
        self.decide(decision(None, "start_verify", start, start + timedelta(hours=1), mode="active", task_id=task))
        box = self.box()
        self.assertIn("carried out: done", box)
        self.assertNotIn("result not recorded", box)

    def test_own_tasks_are_read_for_the_clusters_stores_only_with_explicit_columns(self) -> None:
        self.activate()
        at = self.now - timedelta(hours=2)
        self.own_task("gc", at, at)
        db.record_own_task(pbs_host="other", store="x", kind="gc", started_at=at, ended_at=at, ok=True)
        rows = db.list_own_tasks_for_stores([(HOST, "store-a")], self.now - timedelta(days=1))
        self.assertEqual([(r["pbs_host"], r["store"]) for r in rows], [(HOST, "store-a")])
        self.assertTrue(db.own_tasks_exist([(HOST, "store-a")], self.now - timedelta(days=14)))
        self.assertFalse(db.own_tasks_exist([("nothing", "x")], self.now - timedelta(days=14)))
        self.assertFalse(db.own_tasks_exist([], self.now - timedelta(days=14)))
        with mock.patch("app.db.list_own_tasks", side_effect=AssertionError("unbounded read")):
            self.box()

    # --- Backup Sentinel is the norm: the exception is marked; zoom and pan ---

    def test_a_verify_not_sentinels_on_an_active_datastore_is_drawn_in_lines_and_listed_foreign(self) -> None:
        self.activate()
        at = self.now - timedelta(hours=2)
        self.history("verify", at)
        run = self.box()
        chart = run[run.index('class="rt-chart"') : run.index('class="rt-legend"')]
        (bar,) = re.findall(r'<rect class="rt-bar[^"]*is-verify[^>]*>', chart)
        self.assertIn("is-foreign", bar)
        self.assertIn('data-tooltip="Verify · vm100 vm/100 ‖  ‖', bar)
        self.assertIn("Not started by Backup Sentinel", bar)
        self.assertIn("\nNot started by Backup Sentinel", bar)
        legend = run[run.index('class="rt-legend"') :]
        self.assertIn("lined: not started by Backup Sentinel", legend)
        self.assertIn("rt-swatch is-real is-ink is-foreign", legend)
        jobs = re.search(r'<table class="rt-table rt-rows">.*?</table>', run, re.S).group(0)
        self.assertIn('<span class="rt-foreign" aria-hidden="true">foreign</span>', jobs)
        self.assertIn('<span class="sr-only">Not started by Backup Sentinel</span>', jobs)
        from app.i18n import set_language

        set_language("de")
        run = self.box()
        self.assertIn("schraffiert: nicht von Backup Sentinel gestartet", run)
        self.assertIn(">fremd</span>", run)

    def test_the_toolbar_zooms_the_track_and_survives_the_refresh(self) -> None:
        run = self.box()
        toolbar = run[run.index('class="rt-toolbar"') : run.index('class="rt-scroll"')]
        for needle in ('data-rt-span="6"', 'data-rt-span="24"', 'data-rt-span="all"', 'data-rt-zoom="in"',
                       'data-rt-zoom="out"', 'aria-label="Zoom in"', 'aria-label="Zoom out"', "Drag to pan"):  # fmt: skip
            self.assertIn(needle, toolbar)
        self.assertLess(run.index('class="rt-toolbar"'), run.index('class="rt-chart"'))  # inside the fragment
        self.assertRegex(run, r'class="rt-chart"[^>]*data-now="[\d.]+"')
        self.assertIn('<div class="rt-corner" aria-hidden="true"></div>', run)
        script = (ROOT / "static/js/run-box.js").read_text()
        for needle in (
            'host.style.setProperty("--rt-track"',  # on the host: the refresh replaces only its content
            "event.ctrlKey || event.metaKey",  # Ctrl/⌘ + wheel zooms, a plain wheel is the page's
            "{ passive: false }",
            'event.pointerType !== "mouse"',  # touch scrolls natively
            "setPointerCapture",
            "localStorage.setItem",
            "view.centre = centrePct(m)",  # the time in the middle is kept across the refresh
            "restore();",
            "focus({ preventScroll: true })",
            "reveal(",
        ):
            self.assertIn(needle, script)
        # Three things are kept in the browser: the zoom, the week view and the table's filter.
        self.assertEqual((script.count("localStorage.getItem"), script.count("localStorage.setItem")), (3, 3))
        self.assertIn('(view.week ? "?span=week" : "")', script)  # the week is fetched, not zoomed into
        self.assertEqual(script.count("try {"), script.count("} catch"))
        from app.i18n import set_language

        set_language("de")
        run = self.box()
        for text in ("Ausschnitt", ">6 h<", ">24 h<", ">36 h<", ">7 T<", 'aria-label="Vergrößern"', 'aria-label="Verkleinern"',
                     "Ziehen verschiebt · Strg + Mausrad zoomt"):  # fmt: skip
            self.assertIn(text, run)

    def test_the_kind_colours_are_their_own_in_both_themes(self) -> None:
        css = (ROOT / "static/style.css").read_text()
        light = css[css.index(":root {") : css.index("}", css.index(":root {"))]
        dark = css[css.index('html[data-theme="dark"] {') : css.index("}", css.index('html[data-theme="dark"] {'))]
        for block, values in ((light, ("#1d6fd6", "#d9661a", "#0f8f7e", "#a8820a")),
                              (dark, ("#3b9eff", "#ff8a3d", "#2bc4b0", "#e3c341"))):  # fmt: skip
            for kind, value in zip(("backup", "sync", "verify", "gc"), values, strict=True):
                self.assertIn(f"--kind-{kind}: {value};", block)
        rt = css[css.index("/* — Backup conductor: the dry run (Run tab) —") : css.index("readiness checklist")]
        for kind in ("backup", "sync", "verify", "gc"):
            rules = [line for line in rt.splitlines() if f"is-{kind}" in line and "var(--" in line]
            self.assertTrue(rules, kind)
            for rule in rules:
                self.assertIn(f"var(--kind-{kind})", rule)
                self.assertNotRegex(rule, r"var\(--(running|verify|accent-fill|warn|critical)\)")
        self.assertRegex(rt, r"\.rt-corner,\n\.rt-name,\n\.rt-caption \{\n  position: sticky;")
        self.assertIn("background: var(--panel);", rt)
        self.assertNotIn("rt-own-mark", css)
        self.assertNotIn(".rt-chip.is-active", css)


if __name__ == "__main__":
    unittest.main()
