"""The cluster page's two tabs (gated: database tests truncate tables)."""

import os
import re
import unittest
from pathlib import Path

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase

from app import db

ROOT = Path(__file__).resolve().parents[1]


def setUpModule() -> None:
    db.init_db()


def panel(html: str, name: str) -> str:
    """The markup of one tab panel."""
    start = html.index(f'id="panel-{name}"')
    following = [html.find('class="settings-tab-panel"', start + 10), html.find("</main>", start)]
    return html[start : min(i for i in following if i > 0)] if any(i > 0 for i in following) else html[start:]


class ClusterTabsTest(ClusterPageCase):
    def test_two_tabs_in_the_settings_markup_with_stable_ids(self) -> None:
        html = self.page(ADMIN)
        bar = re.search(r'<div class="node-filter-bar settings-tabs" role="tablist".*?</div>', html, re.S).group(0)
        keys = re.findall(r'role="tab" id="tab-(\w+)" data-tab="(\w+)" aria-controls="panel-(\w+)"', bar)
        self.assertEqual(keys, [("overview", "overview", "overview"), ("run", "run", "run")])
        for key in ("overview", "run"):
            self.assertRegex(html, rf'<div class="settings-tab-panel"[^>]*id="panel-{key}"[^>]*role="tabpanel"')
        self.assertIn(">Overview<", bar)
        self.assertIn(">Run<", bar)
        self.assertNotIn("Restore", bar)

    def test_heading_and_tiles_stay_above_the_tabs(self) -> None:
        html = self.page(ADMIN)
        bar_at = html.index('role="tablist"')
        self.assertLess(html.index("cluster-hero"), bar_at)
        self.assertLess(html.index("cluster-row-stats"), bar_at)
        self.assertLess(html.index("js-sync-form"), bar_at)

    def test_overview_has_topology_alert_and_guest_table(self) -> None:
        html = self.page(ADMIN)
        overview = panel(html, "overview")
        for needle in ("data-topology", 'id="vm-table"', "Backup targets and replication"):
            self.assertIn(needle, overview)
        self.assertNotIn('id="vm-table"', panel(html, "run"))
        self.assertNotIn("data-topology", html[html.index('role="tablist"') :].split('id="panel-run"')[1])

    def test_run_has_the_conductor_box_and_the_scheduled_jobs(self) -> None:
        html = self.page(ADMIN)
        run = panel(html, "run")
        self.assertIn('class="dash-section conductor-box" id="conductor"', run)
        self.assertLess(run.index("conductor-box"), run.index("jobs-box"))
        self.assertNotIn("conductor-box", panel(html, "overview"))
        self.assertNotIn("jobs-box", panel(html, "overview"))

    def test_no_restore_tab_panel_form_or_list(self) -> None:
        for headers in (ADMIN, VIEWER):
            html = self.page(headers)
            for needle in (
                "panel-restore",
                "tab-restore",
                "restore-doc-form",
                "<legend>Recent restore tests",
                "<legend>Document manual restore tests",
                "/restore-tests",
            ):
                self.assertNotIn(needle, html)

    def test_the_restore_due_tile_still_filters_the_guest_table(self) -> None:
        html = self.page(ADMIN)
        self.assertRegex(html, r'<div class="cluster-stat[^"]*" data-tile-filter="restore-overdue">')
        self.assertNotRegex(html, r'<a class="cluster-stat')
        self.assertIn("restore-overdue", panel(html, "overview"))  # the row tag it filters on

    def test_a_restore_hash_opens_the_default_tab(self) -> None:
        # No tab "restore" any more: tabs.js falls back to the first tab for an unknown hash.
        shared = (ROOT / "static" / "js" / "tabs.js").read_text()
        self.assertIn("(own || holder || tabs[0])", shared)

    def test_a_viewer_gets_no_conductor_form_in_the_run_tab(self) -> None:
        html = self.page(VIEWER)
        run = panel(html, "run")
        self.assertNotIn("conductor-form", html)
        self.assertNotIn('action="/clusters/a/conductor', html)
        self.assertIn("jobs-box", run)
        self.assertIn("conductor-mode-line", run)  # mode != off: read-only line

    def test_a_viewer_gets_no_mode_line_while_the_conductor_is_off(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertNotIn("conductor-mode-line", self.page(VIEWER))

    def _markers(self, html: str) -> dict[str, bool]:
        bar = re.search(r'role="tablist".*?</div>', html, re.S).group(0)
        return {
            key: bool(re.search(rf'data-tab="{key}"[^>]*>[^<]*<span class="tab-marker"', bar))
            for key in ("overview", "run")
        }

    def test_run_tab_is_marked_for_admins_while_the_proposal_has_open_guests(self) -> None:
        markers = self._markers(self.page(ADMIN))
        self.assertTrue(markers["run"])  # guest 103 conflicts
        self.assertFalse(markers["overview"])
        self.assertFalse(self._markers(self.page(VIEWER))["run"])

    def test_run_tab_has_no_marker_without_open_guests_or_conflicts(self) -> None:
        db.replace_scheduled_jobs(("cluster", self.cid), [])
        self.assertFalse(self._markers(self.page(ADMIN))["run"])

    def test_german_labels(self) -> None:
        from app.i18n import set_language

        set_language("de")
        bar = re.search(r'role="tablist".*?</div>', self.page(ADMIN), re.S).group(0)
        for label in (">Übersicht<", ">Ablauf<"):
            self.assertIn(label, bar)


class TabScriptTest(unittest.TestCase):
    def test_the_tab_logic_lives_in_one_shared_script(self) -> None:
        shared = (ROOT / "static" / "js" / "tabs.js").read_text()
        self.assertIn('role="tab"', shared)
        self.assertNotIn('role="tab"', (ROOT / "static" / "js" / "settings.js").read_text())
        base = (ROOT / "templates" / "base.html").read_text()
        self.assertLess(base.index("tabs.js"), base.index("tables.js"))  # the right panel is open before sizing

    def test_the_plan_cell_expands_the_row_and_moves_to_the_settings(self) -> None:
        history = (ROOT / "static" / "js" / "vm-history.js").read_text()
        click = history[history.index('table.tBodies[0].addEventListener("click"') :][:400]
        # Its own button first (before "buttons never toggle the row"), then the settings box gets the focus.
        self.assertLess(click.index(".js-open-settings"), click.index("INTERACTIVE"))
        shown = history[history.index("async function showSettings") :][:500]
        self.assertIn("open(row)", shown)
        self.assertIn("scrollIntoView", shown)
        self.assertIn(".focus(", shown)
        self.assertNotIn("data-conductor-edit", history)

    def test_a_malformed_hash_falls_back_to_the_default_tab(self) -> None:
        shared = (ROOT / "static" / "js" / "tabs.js").read_text()
        self.assertIn("try {", shared[shared.index("function fromHash") :][:300])

    def test_the_decide_link_switches_to_the_overview_and_opens_the_guest(self) -> None:
        conductor = (ROOT / "static" / "js" / "conductor.js").read_text()
        decide = conductor[conductor.index("const decide = ") :][:500]
        self.assertIn('window.showTab?.("overview")', decide)
        self.assertIn("showGuestSettings", decide)
        self.assertNotIn("openGuest", conductor)


if __name__ == "__main__":
    unittest.main()
