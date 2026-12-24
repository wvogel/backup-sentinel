"""The cluster page's tabs: Overview, Run, Maintenance, Settings, Readiness, Jobs, Operation (gated: database tests truncate tables)."""

import os
import re
import unittest
from pathlib import Path
from unittest import mock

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
    def tabs(self, html: str) -> list[str]:
        bar = re.search(r'<div class="node-filter-bar settings-tabs" role="tablist".*?</div>', html, re.S).group(0)
        keys = re.findall(r'role="tab" id="tab-([\w-]+)" data-tab="([\w-]+)" aria-controls="panel-([\w-]+)"', bar)
        for key, data, controls in keys:
            self.assertEqual((data, controls), (key, key))
            self.assertRegex(html, rf'<div class="settings-tab-panel"[^>]*id="panel-{key}"[^>]*role="tabpanel"')
        return [key for key, _, _ in keys]

    def test_seven_tabs_for_an_admin_in_the_settings_markup_with_stable_ids(self) -> None:
        html = self.page(ADMIN)  # dry run: readiness and jobs are tabs, "Operation" (the takeover) comes last
        self.assertEqual(
            self.tabs(html),
            ["overview", "run", "run-maintenance", "run-settings", "run-readiness", "run-jobs", "run-ops"],
        )
        bar = re.search(r'role="tablist".*?</div>', html, re.S).group(0)
        for label in (">Overview<", ">Run<", ">Maintenance<", ">Settings<", ">Readiness<", ">Jobs<", ">Operation<"):
            self.assertIn(label, bar)
        self.assertNotIn("Restore", bar)
        self.assertEqual(html.count('role="tabpanel"'), 7)

    def test_an_active_cluster_has_five_tabs_with_operation_last(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")
        html = self.page(ADMIN)
        self.assertEqual(self.tabs(html), ["overview", "run", "run-maintenance", "run-settings", "run-ops"])
        run, ops = panel(html, "run"), panel(html, "run-ops")
        # Run: the switches in one row, then the timeline - no box "Aktiver Betrieb".
        self.assertIn('<div class="sw-row', run)
        self.assertEqual(run.count('class="sw-line'), 2 if "sw-row-two" in run else 1)
        self.assertIn("/clusters/a/conductor/stop", run)  # the cluster's own switch
        self.assertNotIn('id="cluster-active"', run)
        self.assertEqual(html.count('id="sw-cluster-stop"'), 1)  # the cluster's switch (and its dialogs) once
        # Operation: active operation (hand back), the emergency jobs, the long checklist last.
        order = [ops.index(m) for m in ('id="cluster-active"', 'id="jobs"', 'id="readiness"')]
        self.assertEqual(order, sorted(order))
        self.assertNotIn('class="sw-line', ops)
        self.assertIn('data-open-dialog="conductor-cluster-handback"', ops)
        self.assertIn('data-readiness-eager="tab-run-ops"', ops)  # a failed check marks the tab

    def test_after_no_return_the_tab_is_the_emergency_jobs_and_open_points_move_to_run(self) -> None:
        from datetime import UTC, datetime, timedelta
        from unittest import mock

        from app.services.conductor import backup_exec

        now = datetime.now(UTC)
        db.set_conductor_cluster(self.cid, mode="active", no_return_at=now, no_return_by="alice@example.com")
        html = self.page(ADMIN)
        self.assertEqual(self.tabs(html), ["overview", "run", "run-maintenance", "run-settings", "run-ops"])
        bar = re.search(r'role="tablist".*?</div>', html, re.S).group(0)
        self.assertIn(">Emergency jobs<", bar)
        self.assertNotIn(">Operation<", bar)
        ops = panel(html, "run-ops")
        self.assertIn('id="jobs"', ops)
        for gone in ('id="cluster-active"', 'id="readiness"', "<details", "conductor-cluster-handback"):
            self.assertNotIn(gone, ops)
        self.assertNotIn('id="cluster-active"', html)  # nothing open: no box anywhere
        # an open point (PVE refused a guest): its box and the tab's mark are in the Run tab
        refused = {(self.cid, 100): (now + timedelta(hours=1), "guest is locked")}
        with mock.patch.dict(backup_exec._guest_refused, refused):
            html = self.page(ADMIN)
        run, ops = panel(html, "run"), panel(html, "run-ops")
        box = run[run.index('id="cluster-active"') :].split("</fieldset>")[0]
        self.assertIn("Open points", box)
        self.assertIn("guest is locked", box)
        self.assertNotIn("conductor-takeover-actions", box)
        self.assertNotIn('id="cluster-active"', ops)
        bar = re.search(r'role="tablist".*?</div>', html, re.S).group(0)
        self.assertRegex(bar, r'id="tab-run"[^>]*>Run<span class="tab-marker')
        self.assertNotRegex(bar, r'id="tab-run-ops"[^>]*>Emergency jobs<span')

    def test_an_active_cluster_lists_only_the_emergency_jobs(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")
        ops = panel(self.page(ADMIN), "run-ops")
        box = ops[ops.index('id="jobs"') :].split("</fieldset>")[0]
        self.assertIn("Emergency jobs", box)
        self.assertIn("No emergency jobs in place.", box)  # the fixture's jobs are the cluster's former ones
        self.assertNotIn("jobs-table", box)
        self.assertNotIn("jobs-collisions-title", box)
        db.replace_scheduled_jobs(
            ("cluster", self.cid),
            [
                {
                    "kind": "backup",
                    "job_id": "backup-old",
                    "storage": "pbs-a",
                    "schedule": "mon 04:56",
                    "enabled": False,
                },
                {"kind": "backup", "job_id": "bs-emg-d-0123456789", "storage": "pbs-b", "schedule": "sat 03:00"},
            ],
        )
        ops = panel(self.page(ADMIN), "run-ops")
        box = ops[ops.index('id="jobs"') :].split("</fieldset>")[0]
        self.assertIn("pbs-b", box)
        self.assertIn("sat 03:00", box)
        self.assertNotIn("mon 04:56", box)  # a schedule no clock time on the page can look like
        self.assertNotIn("jobs-collisions-title", box)

    def test_the_operation_tab_is_marked_for_what_the_box_warns_about(self) -> None:
        from app.services import proxmox

        db.set_conductor_cluster(self.cid, mode="active")
        bar = re.search(r'role="tablist".*?</div>', self.page(ADMIN), re.S).group(0)
        self.assertNotIn("tab-marker-pve", bar)
        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-last=3"}])
        )  # PVE prunes by itself: its box is in "Operation" now
        html = self.page(ADMIN)
        bar = re.search(r'role="tablist".*?</div>', html, re.S).group(0)
        self.assertRegex(bar, r'data-tab="run-ops"[^>]*>[^<]*<span class="tab-marker tab-marker-pve"')
        self.assertIn('id="pve-prune"', panel(html, "run-ops"))

    def test_the_settings_warn_about_a_fleecing_storage_that_preallocates_and_offer_the_fix(self) -> None:
        """Through the real page and the stored storage list: the warning, its button's own form, and neither
        once the storage is off or no longer used for fleecing."""
        from app.services import proxmox

        def store(**extra: str) -> None:
            listed = [{"storage": "nas-fleece", "type": "nfs", "content": "images", **extra}]
            db.replace_pve_storages(self.cid, proxmox.pve_storages(listed))

        store()
        self.assertNotIn("conductor-prealloc", panel(self.page(ADMIN), "run-settings"))  # not used for fleecing
        db.set_conductor_cluster(self.cid, default_fleecing="nas-fleece")
        settings = panel(self.page(ADMIN), "run-settings")
        self.assertIn("Fleecing | nas-fleece: preallocation \u201cmetadata\u201d", settings)
        self.assertIn('form="prealloc-off-1"', settings)
        form = settings[settings.index('<form id="prealloc-off-1"') :].split("</form>")[0]
        self.assertIn('action="/conductor/fleecing-preallocation/off"', form)
        self.assertIn('name="storage" value="nas-fleece"', form)
        store(preallocation="off")
        self.assertNotIn("conductor-prealloc", panel(self.page(ADMIN), "run-settings"))
        self.assertEqual(db.list_pve_storages(self.cid)[0]["preallocation"], "off")
        db.set_pve_storage_preallocation(self.cid, "nas-fleece", "")
        self.assertIn("conductor-prealloc", panel(self.page(ADMIN), "run-settings"))

        # No settings box, no readiness checklist, no "PVE prunt selbst" box, no gone guests for a viewer.
        self.assertEqual(self.tabs(self.page(VIEWER)), ["overview", "run", "run-jobs", "run-ops"])

    def test_without_jobs_and_without_a_conductor_a_viewer_has_only_the_overview(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.replace_scheduled_jobs(("cluster", self.cid), [])
        with mock.patch("app.web.routes_clusters.job_view.load_safe", return_value=None):
            self.assertEqual(self.tabs(self.page(VIEWER)), ["overview"])
            # An admin still has the settings (to switch the dry run on) and the readiness checklist.
            self.assertEqual(
                self.tabs(self.page(ADMIN)), ["overview", "run-maintenance", "run-settings", "run-readiness"]
            )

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

    def test_each_box_lives_in_its_tab(self) -> None:
        from app.services import proxmox

        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-last=3"}])
        )  # PVE prunes by itself: its box
        html = self.page(ADMIN)
        run, settings = panel(html, "run"), panel(html, "run-settings")
        readiness, jobs, ops = panel(html, "run-readiness"), panel(html, "run-jobs"), panel(html, "run-ops")
        places = {
            "run": ('class="sw-line', 'id="dryrun"', "data-run-fragment"),
            "run-ops": ('id="cluster-active"', "data-takeover-open"),
            "run-settings": (
                'class="dash-section conductor-box" id="conductor"',
                'class="conductor-form"',
                "conductor-retention-form",
                "Proposal from the existing jobs",
                "conductor-conflicts",
            ),
            "run-readiness": ('id="readiness"', "data-readiness-fragment", 'id="pve-prune"'),
            "run-jobs": ("jobs-box", "jobs-collisions-title"),
        }
        panels = {"run": run, "run-settings": settings, "run-readiness": readiness, "run-jobs": jobs, "run-ops": ops}
        for home, needles in places.items():
            for needle in needles:
                self.assertIn(needle, panels[home], (home, needle))
                for other, markup in panels.items():
                    if other != home:
                        self.assertNotIn(needle, markup, (other, needle))
        for markup in panels.values():
            self.assertNotIn('id="vm-table"', markup)
        # The status line (Pause/Stopp) is on the tab "Ablauf" only.
        self.assertEqual(html.count('class="sw-line'), 1)
        self.assertNotIn("conductor-box", panel(html, "overview"))
        self.assertNotIn("jobs-box", panel(html, "overview"))

    def test_the_forms_come_back_to_the_tab_of_their_box(self) -> None:
        from app.services import proxmox

        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-last=3"}])
        )
        html = self.page(ADMIN)
        nexts = {
            key: set(re.findall(r'name="next" value="([^"]*)"', panel(html, key))) for key in ("run", "run-settings")
        }
        self.assertEqual(nexts["run"], {"/clusters/a#run"})  # the status line's pause and stop
        self.assertEqual(nexts["run-settings"], {"/clusters/a#run-settings"})  # the retention
        self.assertIn('id="pve-prune"', panel(html, "run-readiness"))
        # "In PVE abstellen" and its restore (forms only with the token's rights known) land on the box.
        source = (ROOT / "templates" / "_pve_prune.html").read_text()
        self.assertIn("{%- set back = '/clusters/' ~ cluster.slug ~ '#pve-prune' %}", source)
        self.assertEqual(source.count('name="next" value="{{ back }}"'), 2)

    def test_the_run_tab_has_the_switch_then_the_timeline(self) -> None:
        run = panel(self.page(ADMIN), "run")
        positions = [run.index(m) for m in ('class="sw-row', 'class="sw-line', 'id="dryrun"')]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('id="cluster-active"', run)  # take over / hand back: the tab "Betrieb"

    def test_the_guest_dialog_stays_outside_the_tabs(self) -> None:
        html = self.page(ADMIN)
        self.assertIn('id="conductor-bulk"', html)
        source = (ROOT / "templates" / "cluster.html").read_text()
        last_panel = source.rindex('class="settings-tab-panel"')
        closed = source.index("</div>\n{%- endif %}", last_panel)
        self.assertLess(closed, source.index('{% include "_conductor_guest_dialog.html" %}'))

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
        self.assertIn("jobs-box", panel(html, "run-jobs"))
        self.assertIn("conductor-mode-line", run)  # mode != off: read-only line
        self.assertNotIn("conductor-mode-line", self.page(ADMIN))  # admins have the settings box

    def test_a_viewer_gets_no_mode_line_while_the_conductor_is_off(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertNotIn("conductor-mode-line", self.page(VIEWER))

    def _markers(self, html: str) -> dict[str, bool]:
        bar = re.search(r'role="tablist".*?</div>', html, re.S).group(0)
        return {
            key: bool(re.search(rf'data-tab="{key}"[^>]*>[^<]*<span class="tab-marker"', bar))
            for key in ("overview", "run", "run-settings", "run-readiness", "run-jobs")
        }

    def test_settings_tab_is_marked_for_admins_while_the_proposal_has_open_guests(self) -> None:
        markers = self._markers(self.page(ADMIN))
        self.assertEqual([k for k, on in markers.items() if on], ["run-settings"])  # guest 103 conflicts
        self.assertFalse(any(self._markers(self.page(VIEWER)).values()))

    def test_settings_tab_has_no_marker_without_open_guests_or_conflicts(self) -> None:
        db.replace_scheduled_jobs(("cluster", self.cid), [])
        self.assertFalse(self._markers(self.page(ADMIN))["run-settings"])

    def test_the_pve_prune_mark_is_on_the_readiness_tab(self) -> None:
        from app.services import proxmox

        db.replace_scheduled_jobs(("cluster", self.cid), [])
        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-last=3"}])
        )
        bar = re.search(r'role="tablist".*?</div>', self.page(ADMIN), re.S).group(0)
        self.assertEqual(bar.count("tab-marker-pve"), 1)
        self.assertRegex(bar, r'data-tab="run-readiness"[^>]*>[^<]*<span class="tab-marker tab-marker-pve"')

    def test_no_readiness_marker_without_a_live_check(self) -> None:
        # The checklist is asked live (and only cached for a minute): the page knows nothing to mark.
        with mock.patch("app.web.routes_clusters.readiness.check_cluster") as check:
            html = self.page(ADMIN)
        check.assert_not_called()
        self.assertFalse(self._markers(html)["run-readiness"])

    def test_german_labels(self) -> None:
        from app.i18n import set_language

        set_language("de")
        bar = re.search(r'role="tablist".*?</div>', self.page(ADMIN), re.S).group(0)
        for label in (">Übersicht<", ">Ablauf<", ">Einstellungen<", ">Bereitschaft<", ">Jobs<"):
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

    def test_the_fragments_poll_only_while_their_own_tab_is_open(self) -> None:
        for name in ("run-box.js", "readiness-box.js"):
            script = (ROOT / "static" / "js" / name).read_text()
            self.assertIn("host.closest('[role=\"tabpanel\"]')", script, name)
            self.assertIn("!panel.hidden", script, name)

    def test_a_failed_readiness_check_marks_the_operation_tab(self) -> None:
        script = (ROOT / "static" / "js" / "readiness-box.js").read_text()
        self.assertIn("host.dataset.readinessEager", script)
        self.assertIn('host.querySelector(".rd-row.is-missing:not(.is-note)")', script)  # a note marks nothing
        self.assertIn("if (tab) setTimeout(", script)  # one background fetch, only where the page asks for it

    def test_the_readiness_list_keeps_a_box_the_hash_points_at_in_view(self) -> None:
        script = (ROOT / "static" / "js" / "readiness-box.js").read_text()
        keep = script[script.index("function keepHashTarget") :][:500]
        self.assertIn("if (moved) return;", keep)
        self.assertIn("panel.contains(target)", keep)
        self.assertIn("scrollIntoView", keep)
        self.assertIn("if (!loaded) keepHashTarget();", script)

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


class HardwareTooltipTest(ClusterPageCase):
    def test_a_node_says_what_it_is_built_of_at_its_row_and_tab_and_a_pinned_guest_carries_a_pin(self) -> None:
        gib = 1024**3
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE nodes SET hw = %s WHERE cluster_id = %s AND name = 'node-a'",
                (
                    '{"model": "AMD EPYC 9354 32-Core Processor", "sockets": 1, "cores": 32, "threads": 64,'
                    f' "memory_bytes": {256 * gib}}}',
                    self.cid,
                ),
            )
            cur.execute(
                "UPDATE vms SET running = (vmid <> 103), vcpus = 8, memory_bytes = %s WHERE cluster_id = %s",
                (32 * gib, self.cid),
            )
            cur.execute(
                """UPDATE vms SET hw = '{"sockets": 2, "cores": 4, "affinity": "0-7"}' WHERE vmid = 100"""
                " AND cluster_id = %s",
                (self.cid,),
            )
            conn.commit()
        html = self.page(ADMIN)
        tip = (
            ' ‖ " data-tooltip="CPU: AMD EPYC 9354 · Zen 4\nCores: 1 × 32 · 64 threads\n'
            "RAM: 256 GiB\n§ Allocated · 3 on · 1 off\nvCPU: ⟦37+12 ok⟧ 24 of 64 · 37 % · ⟦dim⟧+8\n"
            'RAM: ⟦37+12 ok⟧ 96 GiB of 256 GiB · 37 % · ⟦dim⟧+32 GiB"'
        )
        self.assertEqual(html.count(tip), 2)  # the node's row in the diagram and its tab above the guests
        self.assertRegex(
            html, r'class="topo-node[^"]*" data-node-pick="node-a" data-tooltip-title="node-a ‖ [^"‖]+ ‖ "'
        )
        self.assertRegex(
            html, r'class="node-filter-button" data-node-filter="node-a" data-tooltip-title="node-a ‖ [^"‖]+ ‖ "'
        )
        # node-b: nothing read yet, no tooltip
        self.assertRegex(html, r'data-node-filter="node-b">')
        guest = 'data-tooltip-title="vm100 vm/100 ‖ node-a ‖ " data-tooltip="CPU: 2 × 4 · 8 vCPU\nRAM: 32 GiB\n§ Pinning\nCores: 0-7"'
        self.assertEqual(html.count(guest), 2)  # at the name and at the pin
        self.assertEqual(html.count('class="pin-mark"'), 1)
        self.assertRegex(html, r'data-tooltip-title="vm101 vm/101 ‖ [^"‖]+ ‖ " data-tooltip="CPU: 8 vCPU\nRAM: 32 GiB"')
