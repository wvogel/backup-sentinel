"""The conductor settings on the cluster page (gated: database tests truncate tables)."""

import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.i18n import set_language
from app.services import topology_store
from app.services.conductor import app_defaults
from app.web import (
    activity,  # noqa: F401  (registers the pbs_activity template global)
    auth,
)
from app.web.routes_clusters import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
VIEWER = {"x-forwarded-email": "bob@example.com"}


def setUpModule() -> None:
    db.init_db()


class ConductorPageTestCase(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, scheduled_jobs, conductor_datastore, conductor_namespace, conductor_route,"
                " conductor_pbs RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("a")["id"]
        with db.connect() as conn, conn.cursor() as cur:
            for vmid in (100, 101, 102, 103):
                cur.execute(
                    "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', %s, %s, 'daily')",
                    (self.cid, vmid, f"vm{vmid}"),
                )
            conn.commit()
        self.ids = {g["vmid"]: g["id"] for g in db.list_cluster_guests(self.cid)}
        db.upsert_pbs_connection(
            self.cid,
            {"name": "pbs-a", "api_url": "https://pbs-a.example.de:8007", "api_token_id": "t", "api_token_secret": "s"},
        )
        db.replace_pve_pbs_targets(
            self.cid,
            [
                {"storage_id": s, "server": "pbs-a.example.de", "fingerprint": "x", "datastore": d, "namespace": ""}
                for s, d in (("pbs-a", "store-a"), ("pbs-b", "store-b"))
            ],
        )
        self.route = db.upsert_conductor_route(
            src_host="pbs-a.example.de", src_store="store-a", src_ns="", dst_host="pbs-c.example.de",
            dst_store="store-c", dst_ns="", remote_name="r",
        )  # fmt: skip
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a")
        db.upsert_guest_conductor(self.ids[101], c_cadence="weekly", c_offsite="route", c_route_id=self.route)
        db.upsert_guest_conductor(self.ids[102], c_backup="none")
        db.replace_scheduled_jobs(
            ("cluster", self.cid),
            [
                {"kind": "backup", "job_id": "j1", "storage": "pbs-a", "schedule": "21:00", "vmids": [103]},
                {"kind": "backup", "job_id": "j2", "storage": "pbs-b", "schedule": "22:00", "vmids": [103]},
            ],
        )
        topology_store.refresh_all()
        for name, value in (("ADMINS", "alice@example.com"), ("OPERATORS", "")):
            patch = mock.patch.object(auth, name, auth.parse_names(value))
            patch.start()
            self.addCleanup(patch.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        self.client = TestClient(app)

    def page(self, headers: dict, query: str = "") -> str:
        response = self.client.get(f"/clusters/a{query}", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.text

    def row(self, html: str, vmid: int) -> str:
        return re.search(rf'<tr id="vm-row-{vmid}".*?</tr>', html, re.S).group(0)

    def test_admin_sees_box_column_checkboxes_and_the_resolved_plan(self) -> None:
        html = self.page(ADMIN)
        self.assertIn('<fieldset class="dash-section conductor-box" id="conductor">', html)
        self.assertIn("<legend>Run</legend>", html)
        self.assertIn("Backup → Offsite", html)
        self.assertEqual(html.count('class="conductor-check js-conductor-row"'), 4)
        # Own narrow column for the boxes; the status header stays sortable.
        self.assertRegex(
            html,
            r'<th class="col-select"><input type="checkbox" class="conductor-check-all[^>]*></th>\s*<th aria-sort="none" class="sortable col-status"',
        )
        self.assertRegex(
            self.row(html, 100),
            r'<td class="select-cell"><input[^>]*js-conductor-row[^>]*></td>\s*<td class="status-cell"',
        )
        plain = self.row(html, 100)
        self.assertIn(
            'conductor-plan muted"><span class="conductor-line">pbs-a</span></span>', plain
        )  # follows the cluster default
        weekly = self.row(html, 101)
        self.assertIn(
            '<span class="conductor-line">pbs-a&nbsp;·&nbsp;weekly</span>'
            '<span class="conductor-line">→&nbsp;pbs-c.example.de | store-c</span>',
            weekly,
        )
        self.assertIn("no backup", self.row(html, 102))
        conflicted = self.row(html, 103)
        self.assertIn("conductor-warn", conflicted)
        self.assertIn("pbs-a, pbs-b", conflicted)
        # The conflict is listed in the box with a way to decide.
        self.assertIn('data-conductor-decide="103"', html)

    def test_admin_gets_the_datastore_dialog_at_the_diagram(self) -> None:
        html = self.page(ADMIN)
        # One gear per datastore and one at the PBS box (its dialog has the same classes).
        self.assertEqual(html.count('class="topo-gear"'), 3)
        self.assertEqual(html.count('class="log-dialog conductor-dialog conductor-ds-dialog"'), 3)
        self.assertIn('name="pbs_host" value="pbs-a.example.de"', html)
        self.assertIn('action="/conductor/route/', html)
        self.assertIn("Slow datastore (only 1 heavy task at a time)", html)

    def test_the_datastore_dialog_headline_names_the_pbs_before_the_datastore(self) -> None:
        html = self.page(ADMIN)
        dialogs = html.split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
        dialog = next(d for d in dialogs if 'name="store" value="store-a"' in d)
        self.assertIn('aria-label="Run – pbs-a | store-a"', dialog)
        self.assertRegex(dialog, r'<h3 id="conductor-ds-title-[^"]*">Run – pbs-a | store-a</h3>')

    def test_the_read_threads_field_is_open_on_a_current_pbs_and_locked_on_an_old_one(self) -> None:
        from app.services.conductor import pbs_release

        def field() -> str:
            dialogs = self.page(ADMIN).split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
            dialog = next(d for d in dialogs if 'name="store" value="store-a"' in d)
            return re.search(
                r"<label><span>Verify: read threads <span class=\"help-dot\"[^>]*>\?</span></span>(<input[^>]*>)",
                dialog,
            ).group(1)

        db.set_conductor_datastore("pbs-a.example.de", "store-a", verify_read_threads=4)
        tag = field()  # the release not read yet: open (the planner sends nothing until it is known)
        self.assertIn('name="verify_read_threads"', tag)
        self.assertIn('value="4"', tag)
        self.assertIn('placeholder="4"', tag)
        self.assertIn('min="1"', tag)
        self.assertNotIn("disabled", tag)
        self.assertIn("until the disks are about 90 % busy", self.page(ADMIN))
        with mock.patch.object(pbs_release, "peek", return_value=(4, 0)):
            tag = field()
        self.assertIn("disabled", tag)
        self.assertNotIn("name=", tag)  # not posted: the stored value stays
        self.assertIn('title="From PBS 4.1 on (this PBS: 4.0)"', tag)
        db.set_conductor_datastore("pbs-a.example.de", "store-a", verify_read_threads=None, slow=True)
        self.assertIn('placeholder="4"', field())

    def test_the_header_and_row_cells_line_up(self) -> None:
        for headers, extra in ((ADMIN, 1), (VIEWER, 0)):
            html = self.page(headers)
            head = re.search(r"<thead>.*?</thead>", html, re.S).group(0)
            self.assertEqual(len(re.findall(r"<th[ >]", head)), 10 + extra)
            self.assertEqual(len(re.findall(r"<td[ >]", self.row(html, 100))), 10 + extra)

    def test_viewer_sees_the_column_read_only_when_the_conductor_is_on(self) -> None:
        html = self.page(VIEWER)
        self.assertIn("Backup → Offsite", html)
        self.assertIn("pbs-c.example.de | store-c", html)
        for hidden in ("conductor-box", "js-conductor-row", "conductor-bulk", "topo-gear", "conductor-ds-dialog"):
            self.assertNotIn(hidden, html)

    def test_viewer_sees_nothing_while_the_conductor_is_off(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        html = self.page(VIEWER)
        self.assertNotIn("Backup → Offsite", html)
        # The admin always gets it, to switch it on.
        self.assertIn("Backup → Offsite", self.page(ADMIN))

    def test_proposal_result_is_reported(self) -> None:
        self.assertIn(
            "2 guests taken over, 1 skipped with a conflict, 0 already configured.",
            self.page(ADMIN, "?applied=2&conflicts=1&kept=0"),
        )
        self.assertNotIn("js-save-status", self.page(ADMIN, "?applied=x"))

    def test_retention_grid_shows_defaults_only_where_nothing_is_stored(self) -> None:
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 14, "keep-monthly": 3}, None)
        html = self.page(ADMIN)
        dialogs = html.split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
        dialog = next(d for d in dialogs if 'name="store" value="store-a"' in d)
        other = next(d for d in dialogs if 'name="store" value="store-b"' in d)

        def field(text: str, kind: str, key: str) -> tuple[str, str]:
            tag = re.search(rf'<input[^>]*name="ret\.0\.{kind}\.{key}"[^>]*>', text).group(0)
            found = [re.search(rf'{attr}="([^"]*)"', tag) for attr in ("value", "placeholder")]
            return tuple(m.group(1) if m else "" for m in found)  # a field without a value / grey has no attribute

        # Stored override: its empty fields stay empty; the other row shows the whole default.
        self.assertEqual(field(dialog, "daily", "keep-daily"), ("14", ""))
        self.assertEqual(field(dialog, "daily", "keep-weekly"), ("", ""))
        self.assertEqual(field(dialog, "weekly", "keep-weekly"), ("", "5"))
        self.assertEqual(field(dialog, "weekly", "keep-monthly"), ("", "6"))
        # Nothing stored: both rows show their defaults in grey.
        self.assertEqual(field(other, "daily", "keep-daily"), ("", "30"))
        self.assertEqual(field(other, "daily", "keep-monthly"), ("", "6"))
        # The column labels are given once per namespace block.
        self.assertEqual(dialog.count("conductor-keepgrid-head"), 6)
        self.assertIn("Daily guests", dialog)
        self.assertIn("All fields of a row empty = the default (shown in grey).", dialog)

    def test_a_stale_default_target_stays_visible_in_the_select(self) -> None:
        db.set_conductor_cluster(self.cid, default_storage="gone")
        self.assertIn('<option value="gone" selected>gone (no longer exists)</option>', self.page(ADMIN))

    # --- real choices in the box -------------------------------------------

    @staticmethod
    def storage(name: str, **fields) -> dict:
        return {
            "storage_id": name, "type": "zfspool", "content": ["images"], "nodes": [], "shared": False,
            "disabled": False, **fields,
        }  # fmt: skip

    def give_storages(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO nodes (cluster_id, name, status) VALUES (%s, 'node-a', 'online'), (%s, 'node-b', 'online')",
                (self.cid, self.cid),
            )
            conn.commit()
        db.replace_pve_storages(
            self.cid,
            [
                self.storage("local-zfs"), self.storage("ceph-vm", shared=True),
                self.storage("nfs-fleece", nodes=["node-b"]),
                self.storage("pbs-images", type="pbs", content=["images", "backup"]),
                self.storage("local", content=["iso"]), self.storage("old-nfs", disabled=True),
            ],
        )  # fmt: skip

    @staticmethod
    def options(html: str, name: str) -> list[tuple[str, str, bool]]:
        """(value, text, selected) of the options of the select called `name`."""
        select = re.search(rf'<select name="{re.escape(name)}"[^>]*>(.*?)</select>', html, re.S).group(1)
        return [
            (m.group(1), re.sub(r"\s+", " ", m.group(3)).strip(), "selected" in m.group(2))
            for m in re.finditer(r'<option value="([^"]*)"([^>]*)>(.*?)</option>', select, re.S)
        ]

    def test_fleecing_is_a_choice_of_the_clusters_storages(self) -> None:
        self.give_storages()
        db.set_conductor_cluster(self.cid, default_fleecing="local-zfs")
        html = self.page(ADMIN)
        self.assertNotIn('<input name="default_fleecing"', html)
        self.assertEqual(
            self.options(html, "default_fleecing"),
            [
                ("", "off", False),
                ("ceph-vm", "ceph-vm", False),
                ("local-zfs", "local-zfs", True),
                ("nfs-fleece", "nfs-fleece", False),
            ],
        )

    def test_a_stale_fleecing_default_stays_selectable_and_marked(self) -> None:
        self.give_storages()
        db.set_conductor_cluster(self.cid, default_fleecing="gone")
        self.assertIn(("gone", "gone (no longer exists)", True), self.options(self.page(ADMIN), "default_fleecing"))

    def test_fleecing_per_node_offers_what_the_node_can_use(self) -> None:
        self.give_storages()
        html = self.page(ADMIN)
        node_a = self.options(html, "node_fleecing.node-a")
        node_b = self.options(html, "node_fleecing.node-b")
        self.assertEqual([o[0] for o in node_a], ["default", "off", "ceph-vm", "local-zfs"])
        self.assertEqual([o[0] for o in node_b], ["default", "off", "ceph-vm", "local-zfs", "nfs-fleece"])
        self.assertEqual(node_a[0][1], "default (= off)")
        self.assertEqual([o[0] for o in node_a if o[2]], ["default"])

    def test_the_default_shows_what_it_means_in_the_node_choice_and_a_stored_override_is_selected(self) -> None:
        self.give_storages()
        db.set_conductor_cluster(self.cid, default_fleecing="local-zfs")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM nodes WHERE cluster_id = %s AND name = 'node-b'", (self.cid,))
            db.set_conductor_node(cur.fetchone()["id"], "nfs-fleece")
        html = self.page(ADMIN)
        self.assertEqual(self.options(html, "node_fleecing.node-a")[0][1], "default (= local-zfs)")
        self.assertEqual([o[0] for o in self.options(html, "node_fleecing.node-b") if o[2]], ["nfs-fleece"])
        self.assertIn('<details class="conductor-nodes" open>', html)  # an override exists: the block is open

    def test_the_node_block_is_closed_while_no_node_differs(self) -> None:
        self.give_storages()
        self.assertIn('<details class="conductor-nodes">', self.page(ADMIN))

    def test_offsite_label_and_tooltip_use_the_pbs_display_name_else_the_host(self) -> None:
        # pbs-c is not registered: the host stands in for its name (the source, pbs-a, shows its name).
        weekly = self.row(self.page(ADMIN), 101)
        self.assertIn('<span class="conductor-line">→&nbsp;pbs-c.example.de | store-c</span>', weekly)
        self.assertIn('data-tooltip="Backup: pbs-a · weekly\nOffsite: pbs-c.example.de | store-c"', weekly)
        # Registered under a short name, the label and the tooltip show that name.
        db.upsert_pbs_connection(
            self.cid,
            {
                "name": "offsite-c",
                "api_url": "https://pbs-c.example.de:8007",
                "api_token_id": "t",
                "api_token_secret": "s",
            },
        )
        html = self.page(ADMIN)
        weekly = self.row(html, 101)
        self.assertIn('<span class="conductor-line">→&nbsp;offsite-c | store-c</span>', weekly)
        self.assertIn('data-tooltip="Backup: pbs-a · weekly\nOffsite: offsite-c | store-c"', weekly)
        self.assertNotIn("→&nbsp;pbs-c.example.de", weekly)
        # One route reads the same in the selects and the dialogs.
        self.assertIn(
            (str(self.route), "pbs-a | store-a → offsite-c | store-c", False), self.options(html, "default_route")
        )
        self.assertIn(f'<option value="route:{self.route}">pbs-a | store-a → offsite-c | store-c</option>', html)
        self.assertIn('class="conductor-route-label">pbs-a | store-a → offsite-c | store-c</strong>', html)

    def test_name_spans_carry_the_no_break_class(self) -> None:
        row = self.row(self.page(ADMIN), 100)
        self.assertRegex(
            row,
            r'<td class="vm-name-cell"[^>]*><span class="nowrap-name"><span class="vm-expand-icon"[^>]*>▶</span>vm100</span>',
        )
        self.assertIn('<span class="vm-markers">', row)  # markers wrap together, away from the name
        self.assertRegex(row, r'<td class="muted node-cell"[^>]*><span class="nowrap-name">node-a</span></td>')
        css = (Path(__file__).resolve().parents[1] / "static" / "style.css").read_text()
        rule = css[css.index(".nowrap-name,") :]
        rule = rule[: rule.index("}")]
        for needle in ("white-space: nowrap", "overflow-wrap: normal", "word-break: keep-all", "hyphens: none"):
            self.assertIn(needle, rule)

    def test_default_offsite_offers_every_route(self) -> None:
        other = db.upsert_conductor_route(
            src_host="pbs-a.example.de", src_store="store-b", src_ns="x", dst_host="pbs-c.example.de",
            dst_store="store-d", dst_ns="y", remote_name="r",
        )  # fmt: skip
        db.set_conductor_cluster(self.cid, default_offsite_route=other)
        html = self.page(ADMIN)
        self.assertEqual(
            self.options(html, "default_route"),
            [
                ("", "none", False),
                (str(self.route), "pbs-a | store-a → pbs-c.example.de | store-c", False),
                (str(other), "pbs-a | store-b | x → pbs-c.example.de | store-d | y", True),
            ],
        )
        self.assertNotIn("conductor-routes-hint", html)

    def test_routes_of_other_datastores_are_not_offered_unless_in_use(self) -> None:
        foreign = db.upsert_conductor_route(
            src_host="pbs-z.example.de", src_store="store-z", src_ns="", dst_host="pbs-y.example.de", dst_store="store-y",
            dst_ns="", remote_name="r",
        )  # fmt: skip
        offered = [o[0] for o in self.options(self.page(ADMIN), "default_route")]
        self.assertEqual(offered, ["", str(self.route)])
        db.upsert_guest_conductor(
            self.ids[100], c_offsite="route", c_route_id=foreign
        )  # a guest uses it: stays visible
        self.assertIn(str(foreign), [o[0] for o in self.options(self.page(ADMIN), "default_route")])

    def test_without_routes_the_offsite_choice_says_why(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_route RESTART IDENTITY CASCADE")
            conn.commit()
        html = self.page(ADMIN)
        self.assertEqual([o[0] for o in self.options(html, "default_route")], [""])
        self.assertIn(
            'class="muted conductor-routes-hint">No pull sync job from a datastore of this cluster to a registered PBS was found.',
            html,
        )

    def prefill_proposal(self):
        from app.services.conductor.prefill import Proposal

        route = {"src_host": "pbs-a.example.de", "src_store": "store-a", "src_ns": "", "dst_host": "pbs-c.example.de",
                 "dst_store": "store-c", "dst_ns": "", "remote_name": "r"}  # fmt: skip
        return Proposal("pbs-b", {}, [route], [], 0, "local-zfs", {"node-b": "nfs-fleece"})

    def test_without_stored_settings_the_selects_show_the_proposal_and_say_so(self) -> None:
        from app.services.conductor import proposal_store

        self.give_storages()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM conductor_cluster")
            conn.commit()
        with mock.patch.object(proposal_store, "build", return_value=self.prefill_proposal()):
            html = self.page(ADMIN)
        selected = lambda name: [o[0] for o in self.options(html, name) if o[2]]  # noqa: E731
        self.assertEqual(selected("default_storage"), ["pbs-b"])
        self.assertEqual(selected("default_route"), [str(self.route)])
        self.assertEqual(selected("default_fleecing"), ["local-zfs"])
        self.assertEqual(selected("node_fleecing.node-b"), ["nfs-fleece"])
        self.assertEqual(selected("node_fleecing.node-a"), ["default"])
        self.assertIn('class="muted conductor-prefill">prefilled from the existing jobs – not saved yet</p>', html)
        self.assertIn('<details class="conductor-nodes" open>', html)
        # Nothing was written by looking at it.
        self.assertFalse(db.has_conductor_cluster(self.cid))

    def test_with_stored_settings_the_stored_values_show_and_there_is_no_note(self) -> None:
        from app.services.conductor import proposal_store

        self.give_storages()
        db.set_conductor_cluster(self.cid, default_storage="pbs-a", default_fleecing="ceph-vm")
        with mock.patch.object(proposal_store, "build", return_value=self.prefill_proposal()):
            html = self.page(ADMIN)
        selected = lambda name: [o[0] for o in self.options(html, name) if o[2]]  # noqa: E731
        self.assertEqual(selected("default_storage"), ["pbs-a"])
        self.assertEqual(selected("default_route"), [""])
        self.assertEqual(selected("default_fleecing"), ["ceph-vm"])
        self.assertNotIn("conductor-prefill", html)

    # --- edit at the guest ---------------------------------------------------

    def data(self, html: str) -> dict:
        return json.loads(
            re.search(r'<script type="application/json" id="conductor-data">(.*?)</script>', html, re.S).group(1)
        )

    def test_the_plan_cell_is_the_edit_button_for_admins(self) -> None:
        html = self.page(ADMIN)
        for vmid in (100, 103):
            row = self.row(html, vmid)
            cell = re.search(r'<td class="conductor-cell[^>]*>', row).group(0)
            self.assertIn("is-editable", cell)
            self.assertNotIn("role=", cell)  # the cell keeps its table role
            # A plain button: the row's script expands the guest (no dialog, no id to hand over).
            self.assertRegex(
                row, r'<button type="button" class="conductor-edit js-open-settings" aria-label="[^"]+"[^>]*>'
            )
            self.assertNotIn("data-conductor-edit", row)

    def test_the_compact_icon_tells_the_state_at_a_glance_and_the_tip_the_whole_plan(self) -> None:
        html = self.page(ADMIN)
        none = re.search(r'<span class="conductor-mini is-none"[^>]*>(.*?)</span>', self.row(html, 102), re.S)
        self.assertIsNotNone(none)
        self.assertIn("M6.5 17.5 17.5 6.5", none.group(1))  # crossed circle
        with_offsite = re.search(r'<span class="conductor-mini"[^>]*>(.*?)</svg>', self.row(html, 101), re.S).group(1)
        self.assertIn('<circle cx="18"', with_offsite)  # arrow into a target
        plain = re.search(r'<span class="conductor-mini"[^>]*>(.*?)</svg>', self.row(html, 100), re.S).group(1)
        self.assertIn('<circle cx="12" cy="12" r="3"/>', plain)
        self.assertIn('data-tooltip="Backup: pbs-a · weekly\nOffsite: pbs-c.example.de | store-c"', self.row(html, 101))
        self.assertIn('data-tooltip="no backup"', self.row(html, 102))

    # --- a guest's own retention is marked, a doubled VMID warned of -----------

    def marks(self, html: str, vmid: int) -> list[str]:
        """The tooltips of the retention symbols in the guest's row, in order (backup target, offsite copy)."""
        full = re.search(r'<span class="conductor-full">(.*?)<span class="conductor-mini', self.row(html, vmid), re.S)
        return re.findall(r'<span class="conductor-keep-mark" role="img" aria-label="[^"]*" data-tooltip="([^"]*)"',
                          full.group(1))  # fmt: skip

    def test_a_guest_without_a_retention_of_its_own_has_no_mark(self) -> None:
        html = self.page(ADMIN)
        self.assertEqual((self.marks(html, 100), self.marks(html, 101)), ([], []))
        self.assertNotIn("conductor-keep-mark", html)

    def test_a_guests_own_retention_is_marked_with_its_values_and_the_default(self) -> None:
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 14}, None)
        db.upsert_guest_conductor(self.ids[100], c_retention={"keep-daily": 7, "keep-monthly": 2})
        html = self.page(ADMIN)
        tip = "Own: 7 daily · 2 monthly\nDefault: 14 daily"
        # the mark: the guest and the place in the headline, own and default as rows below
        self.assertEqual(self.marks(html, 100), ["Own: 7 daily · 2 monthly\nDefault: 14 daily"])
        row = self.row(html, 100)
        self.assertRegex(row, r'data-tooltip-title="[^"‖]+ vm/100 ‖ pbs-a \| store-a ‖ "')
        self.assertIn(
            '<span class="conductor-keep-mark" aria-hidden="true">', row
        )  # compact: the symbol at the icon ...
        self.assertIn(f'data-base-tip="Backup: pbs-a\n{tip}"', row)  # ... and the same words in its tooltip
        # marked as the guest's own also when it equals the default (operator's decision)
        db.upsert_guest_conductor(self.ids[100], c_retention={"keep-daily": 14})
        self.assertEqual(self.marks(self.page(ADMIN), 100), ["Own: 14 daily\nDefault: 14 daily"])
        # under "do not prune" the mark says that the values have no effect
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 14}, None, no_prune=True)
        self.assertEqual(
            self.marks(self.page(ADMIN), 100),
            ["Own: 14 daily\nNo effect: “do not prune” applies there"],
        )

    def test_the_offsite_copys_own_retention_has_its_own_mark_behind_the_offsite_place(self) -> None:
        db.set_conductor_namespace("pbs-c.example.de", "store-c", "", {"keep-last": 4}, None)
        db.upsert_guest_conductor(self.ids[101], c_retention_offsite={"keep-last": 2})
        html = self.page(ADMIN)
        self.assertEqual(self.marks(html, 101), ["Own: 2 last\nDefault: 4 last"])
        self.assertIn("‖ pbs-c.example.de | store-c ‖ ", self.row(html, 101))
        self.assertRegex(
            self.row(html, 101), r"→&nbsp;pbs-c\.example\.de \| store-c&nbsp;<span class=\"conductor-keep-mark\""
        )
        # both: the backup target's first
        db.upsert_guest_conductor(self.ids[101], c_retention={"keep-weekly": 9})
        both = self.marks(self.page(ADMIN), 101)
        self.assertEqual([m.split("\n")[0] for m in both], ["Own: 9 weekly", "Own: 2 last"])
        # a guest that is not copied any more: its stored offsite retention marks nothing
        db.upsert_guest_conductor(self.ids[101], c_offsite="none", c_route_id=None, c_retention=None)
        self.assertEqual(self.marks(self.page(ADMIN), 101), [])

    def test_a_vmid_another_cluster_backs_up_into_the_same_namespace_is_warned_of(self) -> None:
        self.assertNotIn("Duplicate VM ID", self.page(ADMIN))
        db.create_cluster("B", "b", "https://pve-b.example.de:8006", "secret")
        other = db.get_cluster_by_slug("b")["id"]
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-x', 100, 'twin', 'daily')",
                (other,),
            )
            conn.commit()
        db.replace_pve_pbs_targets(
            other,
            [{"storage_id": "pbs-x", "server": "pbs-a.example.de", "fingerprint": "x", "datastore": "store-a",
              "namespace": ""}],
        )  # fmt: skip
        db.set_conductor_cluster(other, default_storage="pbs-x")
        html = self.page(ADMIN)
        tip = "Duplicate VM ID: twin vm/100 (B) uses the same group in pbs-a | store-a. It is pruned by the stricter rule."
        head = "vm100 vm/100 ‖ node-a ‖ "  # the headline in parts: the guest and its node
        self.assertIn(f'<span class="conductor-warn" role="img" aria-label="{tip}" data-tooltip-title="{head}" data-tooltip="{tip}">',
                      self.row(html, 100))  # fmt: skip
        self.assertNotIn("Duplicate VM ID", self.row(html, 101))
        # the readiness list says the same, as a note (never "missing"), for this cluster's guest only
        from types import SimpleNamespace

        from app.services.conductor import readiness

        (check,) = readiness._shared_group(SimpleNamespace(cluster={"id": self.cid}), None)
        self.assertEqual((check.key, check.ok, check.info), ("shared_group:100", False, True))
        self.assertEqual(check.title, "vm100 vm/100 shares its backup group with a guest of another cluster")
        self.assertEqual(check.detail, tip)
        # a twin that is no longer in PVE (the guest moved here, say) is no duplicate
        with mock.patch.object(db, "list_cluster_guests", side_effect=lambda cid, real=db.list_cluster_guests: [
            {**g, "gone": cid == other} for g in real(cid)
        ]):  # fmt: skip
            self.assertNotIn("Duplicate VM ID", self.page(ADMIN))
        db.set_conductor_cluster(other, default_storage=None)  # the twin is not backed up there any more
        self.assertEqual(readiness._shared_group(SimpleNamespace(cluster={"id": self.cid}), None), [])

    def test_the_run_tab_marker_comes_from_the_service(self) -> None:
        from app.services.conductor import page

        view = page.build(db.get_cluster_by_slug("a"), db.vm_governance_rows(self.cid), None, True)
        self.assertTrue(view["run_attention"])  # guest 103 conflicts
        view = page.build(db.get_cluster_by_slug("a"), db.vm_governance_rows(self.cid), None, False)
        self.assertFalse(view["run_attention"])

    def test_the_dialog_data_knows_each_guests_node_and_what_its_node_can_use(self) -> None:
        self.give_storages()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET node_name = 'node-b' WHERE vmid = 103")
            conn.commit()
        data = self.data(self.page(ADMIN))
        self.assertEqual(data["guests"][str(self.ids[100])], {"node": "node-a"})
        self.assertEqual(data["guests"][str(self.ids[103])], {"node": "node-b"})
        self.assertEqual(set(data), {"guests", "fleecing_by_node"})  # the rest lives in the guest's own form
        self.assertEqual(
            data["fleecing_by_node"],
            {"node-a": ["ceph-vm", "local-zfs"], "node-b": ["ceph-vm", "local-zfs", "nfs-fleece"]},
        )

    def test_the_plan_cell_is_plain_for_viewers(self) -> None:
        html = self.page(VIEWER)
        row = self.row(html, 100)
        cell = re.search(r'<td class="conductor-cell[^>]*>', row).group(0)
        for word in ("is-editable", "role=", "tabindex"):
            self.assertNotIn(word, cell)
        for word in ("conductor-edit", "js-open-settings", "<button"):
            self.assertNotIn(word, row)
        self.assertNotIn("conductor-data", html)

    def test_the_hint_above_the_table_shows_while_the_conductor_is_in_use(self) -> None:
        self.assertIn(
            'class="muted conductor-edit-hint">Click &#34;Backup → Offsite&#34; or expand the row to see the backup settings of one VM;',
            self.page(ADMIN),
        )
        self.assertNotIn("conductor-edit-hint", self.page(VIEWER))

    def test_no_hint_while_the_mode_is_off_and_nothing_is_stored(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM conductor_cluster")
            cur.execute("UPDATE vm_policies SET c_backup = 'default', c_cadence = 'daily', c_offsite = 'default'")
            conn.commit()
        self.assertNotIn("conductor-edit-hint", self.page(ADMIN))
        db.set_conductor_cluster(self.cid, mode="off")  # a row of its own: the cluster is configured
        self.assertIn("conductor-edit-hint", self.page(ADMIN))

    def dialog(self, html: str) -> str:
        return re.search(
            r'<dialog class="log-dialog conductor-dialog" id="conductor-bulk".*?</dialog>', html, re.S
        ).group(0)

    def test_the_dialog_is_one_form_with_a_choice_per_field(self) -> None:
        self.give_storages()
        db.set_conductor_cluster(self.cid, default_fleecing="local-zfs")
        dialog = self.dialog(self.page(ADMIN))
        self.assertEqual(
            self.options(dialog, "target"),
            [
                ("default", "default (= pbs-a)", True),
                ("none", "no backup", False),
                ("storage:pbs-a", "pbs-a", False),
                ("storage:pbs-b", "pbs-b", False),
            ],
        )
        self.assertEqual(
            [o[:2] for o in self.options(dialog, "offsite")],
            [
                ("default", "default (= none)"),
                ("none", "none"),
                (f"route:{self.route}", "pbs-a | store-a → pbs-c.example.de | store-c"),
            ],
        )
        self.assertEqual(
            [o[:2] for o in self.options(dialog, "cadence")],
            [("daily", "daily"), ("weekly", "weekly"), ("hourly", "every N hours (daytime)")],
        )
        self.assertEqual(
            [o[:2] for o in self.options(dialog, "fleecing")],
            [
                ("", "– unchanged –"),
                ("default", "default (= local-zfs)"),
                ("off", "off"),
                ("ceph-vm", "ceph-vm"),
                ("local-zfs", "local-zfs"),
                ("nfs-fleece", "nfs-fleece"),
            ],
        )
        self.assertEqual(len(re.findall(r'<input type="number"[^>]*name="keep-', dialog)), 6)
        self.assertNotIn("<datalist", dialog)
        self.assertNotIn("data-mode", dialog)  # the dialog is for several guests only
        self.assertNotIn("js-conductor-title", dialog)

    def test_the_default_labels_show_the_resolved_defaults(self) -> None:
        db.set_conductor_cluster(self.cid, default_offsite_route=self.route)
        dialog = self.dialog(self.page(ADMIN))
        self.assertIn("default (= pbs-a | store-a → pbs-c.example.de | store-c)", dialog)

    def test_the_bar_offers_no_backup_as_a_target_value(self) -> None:
        html = self.page(ADMIN)
        self.assertIn('name="target" value="none"', html)
        self.assertNotIn('name="backup" value="none"', html)

    def test_a_namespace_is_a_pull_target_when_a_sync_writes_into_it(self) -> None:
        from app.services import pbs_topology
        from app.services.conductor import page as conductor_page

        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        job = {"job_id": "s1", "direction": "pull", "store": "store-a", "ns": "copy"}
        empty = (
            "remote_name",
            "remote_host",
            "remote_fingerprint",
            "remote_store",
            "remote_ns",
            "schedule",
            "last_run_state",
        )
        db.replace_pbs_sync_jobs(pbs_id, [job | dict.fromkeys(empty, "")])
        db.upsert_conductor_route(
            src_host="pbs-c.example.de", src_store="store-c", src_ns="", dst_host="pbs-a.example.de",
            dst_store="store-a", dst_ns="", remote_name="c",
        )  # fmt: skip
        topology = {
            "columns": [[{"conn_id": pbs_id, "stores": [{"id": "n1", "store": "store-a"}]}]],
            "edges": [
                {"to": "n1", "to_ns": "", "kind": "primary"},  # a guest backs up here AND a route pulls here
                {"to": "n1", "to_ns": "copy", "kind": "sync"},
                {"to": "n1", "to_ns": "direct", "kind": "primary"},
            ],
        }
        connections = db.list_pbs_connections()
        stores = conductor_page._datastores(
            topology,
            connections,
            db.list_conductor_routes(),
            pbs_topology.display_names(connections),
            conductor_page.load_inherit(pbs_topology.display_names(connections)),
        )
        pulls = {ns["ns"]: ns["pull"] for ns in stores["n1"]["namespaces"]}
        self.assertEqual(pulls, {"": True, "copy": True, "direct": False})

    # --- retention in the Run tab, the PBS dialog, inherited values with their source -------------------------

    def register_pbs_c(self) -> None:
        """The offsite destination of the fixture's route as a registered PBS (only those can be written to)."""
        db.upsert_pbs_connection(
            self.cid,
            {"name": "pbs-c", "api_url": "https://pbs-c.example.de:8007", "api_token_id": "t", "api_token_secret": "s"},
        )

    def block(self, html: str) -> str:
        return re.search(r'<form action="/conductor/retention".*?</form>', html, re.S).group(0)

    def test_the_run_tab_has_a_retention_grid_per_target_and_per_offsite_destination(self) -> None:
        self.register_pbs_c()
        html = self.page(ADMIN)
        block = self.block(html)
        self.assertIn("<legend>Retention</legend>", block)
        self.assertIn('name="next" value="/clusters/a#run-settings"', block)
        names = re.findall(r'<strong class="conductor-ns-name">(.*?)</strong>', block, re.S)
        plain = [re.sub(r"<[^>]+>", "", n).strip() for n in names]
        self.assertEqual(plain, ["pbs-a | store-a", "pbs-a | store-b", "Offsite: pbs-c | store-c"])
        # Each grid names its namespace and has its rows; the header (the keep-* names) once per grid.
        self.assertEqual(block.count('name="ns_store"'), 3)
        self.assertEqual(block.count("conductor-keepgrid-head"), 3 * 6)
        self.assertEqual(block.count(">Daily guests<"), 2)
        self.assertEqual(block.count(">Weekly guests<"), 2)
        self.assertEqual(block.count(">Offsite copies<"), 1)

    def grid_of(self, block: str, store: str) -> str:
        parts = block.split('<div class="conductor-ns">')[1:]
        return next(p for p in parts if f'name="ns_store" value="{store}"' in p)

    def test_the_run_tab_says_how_many_groups_are_not_pruned_per_namespace(self) -> None:
        pid = next(c["id"] for c in db.list_pbs_connections(self.cid) if c["name"] == "pbs-a")
        rows = lambda *ids: [{"backup_type": "vm", "backup_id": str(i), "backup_time": 1000} for i in ids]  # noqa: E731
        # vm102 has no backup target (backup "none"): its old group is not pruned where it lies.
        db.replace_pbs_snapshots(pid, {("store-a", ""): rows(100, 102), ("store-b", ""): rows(103)})
        block = self.block(self.page(ADMIN))
        self.assertIn("1 group is not pruned (guests without a backup target)", self.grid_of(block, "store-a"))
        self.assertNotIn("not pruned (guests", self.grid_of(block, "store-b"))  # none there: no line
        set_language("de")
        block = self.block(self.page(ADMIN))
        self.assertIn("1 Gruppe wird nicht geprunt (Gäste ohne Backup-Ziel)", self.grid_of(block, "store-a"))

    def test_the_not_pruned_line_makes_no_pbs_call(self) -> None:
        from app.services import pbs

        with mock.patch.object(pbs, "_pbs_get_payload", side_effect=AssertionError("no PBS call")):
            self.block(self.page(ADMIN))

    def test_a_namespace_that_is_both_a_target_and_a_pull_destination_appears_once(self) -> None:
        db.upsert_conductor_route(
            src_host="pbs-c.example.de", src_store="store-c", src_ns="", dst_host="pbs-a.example.de",
            dst_store="store-a", dst_ns="", remote_name="back",
        )  # fmt: skip
        db.upsert_guest_conductor(self.ids[100], c_offsite="route", c_route_id=self.route)
        names = re.findall(r'name="ns_store" value="([^"]*)"', self.block(self.page(ADMIN)))
        self.assertEqual(sorted(names), sorted(set(names)))

    def test_the_run_tab_and_the_datastore_dialog_show_the_same_namespace_rows(self) -> None:
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 14}, {"keep-weekly": 3})
        html = self.page(ADMIN)
        block = self.block(html)
        dialogs = html.split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
        dialog = next(d for d in dialogs if 'name="store" value="store-a"' in d)
        for text in (block, dialog):
            self.assertRegex(text, r'name="ret\.0\.daily\.keep-daily" value="14"')
            self.assertRegex(text, r'name="ret\.0\.weekly\.keep-weekly" value="3"')
        # One macro: the same markup of the grid in both.
        grid = re.search(r'<div class="conductor-keepgrid">.*?</div>', block, re.S).group(0)
        self.assertIn(grid, dialog)

    def test_greyed_values_say_where_they_come_from(self) -> None:
        self.register_pbs_c()

        def title_of(html: str, name: str) -> tuple[str, str]:
            tag = re.search(rf'<input[^>]*name="{re.escape(name)}"[^>]*>', html).group(0)
            return re.search(r'placeholder="([^"]*)"', tag).group(1), re.search(r'title="([^"]*)"', tag).group(1)

        block = lambda: self.block(self.page(ADMIN))  # noqa: E731
        self.assertEqual(title_of(block(), "ret.0.daily.keep-daily"), ("30", "built-in default"))
        app_defaults.save("retention", {"retention_daily": {"keep-daily": 20}}, "tester")
        self.addCleanup(app_defaults.reset, "retention", "tester")
        self.assertEqual(title_of(block(), "ret.0.daily.keep-daily"), ("20", "app default (Settings → Run)"))
        db.set_conductor_pbs("pbs-a.example.de", retention_daily={"keep-daily": 40})
        self.assertEqual(title_of(block(), "ret.0.daily.keep-daily"), ("40", "from PBS pbs-a"))
        # A stored value that equals the inherited one is shown as a value (not grey).
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-daily": 40}, None)
        tag = re.search(r'<input[^>]*name="ret\.0\.daily\.keep-daily"[^>]*>', block()).group(0)
        self.assertIn('value="40"', tag)
        # Offsite: the PBS has none, the app has none: built-in; then the PBS's own.
        self.assertEqual(title_of(block(), "ret.2.offsite.keep-last"), ("4", "built-in default"))
        db.set_conductor_pbs("pbs-c.example.de", retention_offsite={"keep-last": 9})
        self.assertEqual(title_of(block(), "ret.2.offsite.keep-last"), ("9", "from PBS pbs-c"))

    def test_the_cluster_times_show_what_they_inherit(self) -> None:
        html = self.page(ADMIN)
        tag = re.search(r'<input[^>]*name="start_time"[^>]*>', html).group(0)
        self.assertIn('placeholder="18:30"', tag)
        self.assertIn('title="built-in default"', tag)
        self.assertNotIn(" value=", tag.replace('value=""', ""))
        self.assertIn("default (= Friday)", html)
        app_defaults.save("day", {"start_time": "19:15", "weekly_day": 2}, "tester")
        self.addCleanup(app_defaults.reset, "day", "tester")
        html = self.page(ADMIN)
        self.assertRegex(
            html, r'<input[^>]*name="start_time"[^>]*placeholder="19:15"[^>]*title="app default \(Settings → Run\)"'
        )
        self.assertIn("default (= Wednesday)", html)
        db.set_conductor_cluster(self.cid, start_time="20:00")
        self.assertRegex(self.page(ADMIN), r'<input[^>]*name="start_time" value="20:00"')

    def test_datastore_numbers_and_route_windows_say_where_they_come_from(self) -> None:
        html = self.page(ADMIN)
        dialogs = html.split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
        dialog = next(d for d in dialogs if 'name="store" value="store-a"' in d)
        self.assertRegex(dialog, r'name="gc_interval_days"[^>]*placeholder="7" title="built-in default"')
        db.set_conductor_pbs("pbs-a.example.de", gc_interval_days=5)
        html = self.page(ADMIN)
        dialogs = html.split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
        dialog = next(d for d in dialogs if 'name="store" value="store-a"' in d)
        self.assertRegex(dialog, r'name="gc_interval_days"[^>]*placeholder="5" title="from PBS pbs-a"')
        # The route inherits its windows: the box is ticked, the title names the source.
        self.assertRegex(
            dialog,
            r'<label class="conductor-checkline" title="built-in default"><input type="checkbox" name="inherit_windows"[^>]*checked',
        )

    def test_a_route_with_its_own_windows_is_not_ticked_and_still_names_what_inheriting_gives(self) -> None:
        db.update_conductor_route(self.route, windows=[{"from": [1, "20:00"], "to": [2, "06:00"]}])
        app_defaults.save("sync", {"windows": [{"from": [5, "10:00"], "to": [6, "10:00"]}]}, "tester")
        self.addCleanup(app_defaults.reset, "sync", "tester")
        html = self.page(ADMIN)
        dialogs = html.split('<dialog class="log-dialog conductor-dialog conductor-ds-dialog"')[1:]
        dialog = next(d for d in dialogs if 'name="store" value="store-a"' in d)
        box = re.search(r'<label class="conductor-checkline" title="([^"]*)"><input[^>]*inherit_windows[^>]*>', dialog)
        self.assertEqual(box.group(1), "app default (Settings → Run)")
        self.assertNotIn("checked", box.group(0))
        self.assertIn('name="win_from_time" value="20:00"', dialog)

    def test_a_source_tooltip_only_where_the_field_inherits(self) -> None:
        def tag(html: str, name: str, nth: int = 0) -> str:
            return re.findall(rf'<(?:input|select)[^>]*name="{name}"[^>]*>', html)[nth]

        html = self.page(ADMIN)
        # nth 0 = the PBS dialog, 1 = the datastore dialog of store-a; the cluster form has the times.
        for name in ("gc_interval_days", "verify_recheck_days"):
            self.assertIn("title=", tag(html, name, 0))
            self.assertIn("title=", tag(html, name, 1))
        for name in ("start_time", "night_end"):
            self.assertIn("title=", tag(html, name))
        db.set_conductor_pbs("pbs-a.example.de", pulls_per_direction=2, gc_interval_days=5, verify_recheck_days=9)
        db.set_conductor_datastore("pbs-a.example.de", "store-a", gc_interval_days=3, verify_recheck_days=8)
        db.set_conductor_cluster(self.cid, start_time="19:00", night_end="06:00", weekly_day=2)
        html = self.page(ADMIN)
        for name in ("pulls_per_direction", "gc_interval_days", "verify_recheck_days"):
            self.assertNotIn("title=", tag(html, name, 0), name)  # the PBS dialog
        for name in ("gc_interval_days", "verify_recheck_days"):
            self.assertNotIn("title=", tag(html, name, 1), name)  # the datastore dialog
        for name in ("start_time", "night_end", "weekly_day"):
            self.assertNotIn("title=", tag(html, name), name)

    def test_a_pull_target_with_different_legacy_values_says_so(self) -> None:
        db.set_conductor_namespace("pbs-c.example.de", "store-c", "", {"keep-daily": 14}, {"keep-weekly": 3})
        self.register_pbs_c()
        block = self.block(self.page(ADMIN))
        self.assertIn("before: daily (keep-daily 14), weekly (keep-weekly 3) – saving sets both", block)
        db.set_conductor_namespace("pbs-c.example.de", "store-c", "", {"keep-last": 4}, {"keep-last": 4})
        self.assertNotIn("saving sets both", self.block(self.page(ADMIN)))

    def test_the_selection_dialog_says_what_empty_fields_mean(self) -> None:
        self.assertIn("All fields empty = each guest follows its default again.", self.page(ADMIN))

    def test_the_pbs_gear_and_dialog_are_for_admins_only(self) -> None:
        html = self.page(ADMIN)
        self.assertIn('data-open-dialog="conductor-pbs-', html)
        dialog = re.search(
            r'<dialog class="log-dialog conductor-dialog conductor-ds-dialog" id="conductor-pbs-.*?</dialog>',
            html,
            re.S,
        ).group(0)
        self.assertIn('aria-label="Run – pbs-a"', dialog)
        self.assertIn('action="/conductor/pbs"', dialog)
        self.assertIn('name="pbs_host" value="pbs-a.example.de"', dialog)
        for field in (
            "pulls_per_direction",
            "line_mbit",
            "gc_interval_days",
            "verify_recheck_days",
            "pbs.daily.keep-daily",
            "pbs.weekly.keep-weekly",
            "pbs.offsite.keep-last",
        ):
            self.assertIn(f'name="{field}"', dialog)
        self.assertRegex(dialog, r'name="pulls_per_direction"[^>]*placeholder="1" title="built-in default"')
        # The PBS has no level above the app: an empty field there says so, never "from PBS".
        self.assertNotIn("from PBS", dialog)
        for headers in (VIEWER, {}):
            seen = self.client.get("/clusters/a", headers=headers).text
            for needle in ("conductor-pbs-", "/conductor/pbs", "/conductor/retention", "conductor-ret-box"):
                self.assertNotIn(needle, seen)

    def test_the_pbs_dialog_shows_its_values_and_the_app_defaults_in_grey(self) -> None:
        db.set_conductor_pbs("pbs-a.example.de", gc_interval_days=5, retention_weekly={"keep-weekly": 8})
        app_defaults.save("retention", {"retention_daily": {"keep-daily": 21}}, "tester")
        self.addCleanup(app_defaults.reset, "retention", "tester")
        html = self.page(ADMIN)
        dialog = re.search(
            r'<dialog class="log-dialog conductor-dialog conductor-ds-dialog" id="conductor-pbs-.*?</dialog>',
            html,
            re.S,
        ).group(0)
        self.assertRegex(dialog, r'name="gc_interval_days" min="1" max="30" value="5"')
        self.assertRegex(dialog, r'name="pbs.weekly.keep-weekly" value="8"')
        self.assertRegex(dialog, r'name="pbs.daily.keep-daily" placeholder="21" title="app default \(Settings → Run\)"')

    def test_german_wording(self) -> None:
        set_language("de")
        html = self.page(ADMIN)
        for text in (
            "<legend>Ablauf</legend>",
            "kein Backup",
            "Dry-Run",
            "Langsamer Datastore (nur 1 schwerer Vorgang gleichzeitig)",
        ):
            self.assertIn(text, html)


class LightPageTests(unittest.TestCase):
    """The maintenance light at the PBS box: from the last tick, never from a new read."""

    HOST = "pbs-a.example.de"

    def setUp(self) -> None:
        from conductor_page_fixture import ClusterPageCase

        self.case = ClusterPageCase()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        from app.services.conductor import engine

        engine.reset()
        self.addCleanup(engine.reset)
        self.engine = engine

    def tick(self, *tasks, known=True, plan=()):
        from datetime import UTC, datetime, timedelta

        from app.services.conductor.model import Datastore, State
        from app.services.conductor.observer import Observation

        now = datetime.now(UTC)
        stores = tuple(
            Datastore((self.HOST, s), "dry_run", False, 7, 30, now - timedelta(days=1), known)
            for s in ("store-a", "store-b")
        )
        state = State(now=now, datastores=stores, tasks=tuple(t(now) for t in tasks))
        self.engine._last = (Observation(state), list(plan))

    @staticmethod
    def running(kind, **kw):
        from datetime import timedelta

        from app.services.conductor.model import Task

        def make(now):
            return Task(kind, ("pbs-a.example.de", "store-a"), "", kw.pop("group", ""), "", kw.pop("src", None),
                        now - timedelta(minutes=25), False)  # fmt: skip

        return make

    def dot(self, html: str) -> str:
        found = re.findall(r'<button type="button" class="topo-light [^>]*>.*?</button>', html, re.S)
        self.assertEqual(len(found), 1, html[:200])
        return found[0]

    def test_no_dot_before_the_first_tick(self) -> None:
        self.assertNotIn("topo-light", self.case.page(ADMIN))

    def test_no_dot_when_the_last_tick_is_old(self) -> None:
        from datetime import timedelta

        self.tick()
        obs, plan = self.engine._last
        from dataclasses import replace

        self.engine._last = (replace(obs, state=replace(obs.state, now=obs.state.now - timedelta(minutes=30))), plan)
        self.assertNotIn("topo-light", self.case.page(ADMIN))

    def test_the_dot_has_a_text_label_and_an_aria_label_for_every_colour(self) -> None:
        cases = {
            "green": ((), "Free"),
            "yellow": ((self.running("verify", group="vm/100"),), "Busy"),
            "red": ((self.running("gc"),), "Do not interrupt"),
        }
        for color, (tasks, word) in cases.items():
            with self.subTest(color=color):
                self.tick(*tasks)
                dot = self.dot(self.case.page(ADMIN))
                self.assertIn(f"topo-light-{color}", dot)
                self.assertRegex(dot, rf'<span class="topo-light-word">{word}</span>')
                self.assertIn(f'aria-label="Maintenance status of pbs-a: {word}"', dot)

    def test_a_viewer_sees_the_dot_and_its_lines_but_no_gear(self) -> None:
        self.tick(self.running("gc"))
        html = self.case.page(VIEWER)
        self.dot(html)
        dialog = re.search(r'<dialog class="log-dialog light-dialog" id="pbs-light-\d+".*?</dialog>', html, re.S).group(
            0
        )
        self.assertIn("<legend>Running now</legend>", dialog)
        # one row, its values in columns: kind, place (never a datastore without its PBS), start, how long, cost
        self.assertRegex(
            dialog, r'<strong role="cell">GC</strong>\s*<span role="cell" class="light-what">pbs-a \| store-a</span>'
        )
        self.assertRegex(dialog, r'class="is-num">\d\d:\d\d</span>\s*<span role="cell" class="is-num">25 min</span>')
        self.assertIn("status-text-critical", dialog)
        self.assertIn("starts over", dialog)
        self.assertIn("An abort loses everything", dialog)  # the sentence: the cost's tooltip
        self.assertNotIn("<form", dialog)
        self.assertNotIn('class="topo-gear"', html)

    def test_what_is_due_is_listed_apart(self) -> None:
        from app.services.conductor.model import Action

        self.tick(plan=[Action(kind="start_verify", ds=(self.HOST, "store-a"), group="vm/100")])
        html = self.case.page(ADMIN)
        self.assertIn("topo-light-yellow", self.dot(html))
        self.assertIn("<legend>Due within the next hour</legend>", html)

    def test_an_unreadable_pbs_is_neither_green_nor_a_guess(self) -> None:
        self.tick(known=False)
        html = self.case.page(ADMIN)
        dot = self.dot(html)
        self.assertIn("topo-light-unknown", dot)
        self.assertIn("Unreadable", dot)
        self.assertNotIn("topo-light-green", html)
        self.assertIn("Whether anything runs there is unknown", html)

    def test_german_words(self) -> None:
        self.tick(self.running("gc"))
        set_language("de")
        self.assertIn("Nicht unterbrechen", self.dot(self.case.page(ADMIN)))

    def test_the_open_page_is_told_where_to_ask_for_the_lights_again(self) -> None:
        self.tick(self.running("backup", group="vm/100"))
        html = self.case.page(VIEWER)
        self.assertIn('data-lights-fragment="/clusters/a/conductor/lights-fragment"', html)
        # the part of the dialog that is renewed, apart from its forms
        self.assertRegex(html, r'<div class="light-live" data-light-live>\s*<p class="light-state topo-light-yellow"')
        self.assertIn("data-light-asof", html)

    def test_the_fragment_says_the_lights_of_the_last_tick(self) -> None:
        get = lambda: self.case.client.get("/clusters/a/conductor/lights-fragment", headers=VIEWER)  # noqa: E731
        self.tick(self.running("backup", group="vm/100"))
        busy = get()
        self.assertEqual(busy.status_code, 200)
        self.assertRegex(busy.text, r'<section data-light="\d+">')
        self.assertIn("topo-light-yellow", self.dot(busy.text))
        self.assertIn("<legend>Running now</legend>", busy.text)
        self.assertNotIn("<form", busy.text)
        self.assertNotIn("<dialog", busy.text)
        # the backup has ended: the next tick no longer names it, and neither does the fragment
        self.tick()
        free = get()
        self.assertIn("topo-light-green", self.dot(free.text))
        self.assertNotIn("Running now", free.text)

    def test_a_page_loaded_before_the_first_tick_gets_its_lights_later(self) -> None:
        # no tick yet (right after a restart): no light, but the place to ask and the box to put it in
        html = self.case.page(ADMIN)
        self.assertNotIn('class="topo-light ', html)
        self.assertIn('data-lights-fragment="/clusters/a/conductor/lights-fragment"', html)
        slot = re.search(r'data-light-slot="(\d+)"', html)
        self.assertIsNotNone(slot)
        self.tick(self.running("backup", group="vm/100"))
        late = self.case.client.get("/clusters/a/conductor/lights-fragment?dialogs=1", headers=ADMIN)
        self.assertEqual(late.status_code, 200)
        self.assertIn(f'<section data-light="{slot.group(1)}">', late.text)
        self.assertIn(f'<dialog class="log-dialog light-dialog" id="pbs-light-{slot.group(1)}"', late.text)
        self.assertIn('action="/conductor/pbs/maintenance"', late.text)
        # a viewer's dialog comes without the form
        viewer = self.case.client.get("/clusters/a/conductor/lights-fragment?dialogs=1", headers=VIEWER)
        self.assertIn("<dialog", viewer.text)
        self.assertNotIn("<form", viewer.text)

    def test_the_fragment_is_empty_without_a_recent_tick(self) -> None:
        response = self.case.client.get("/clusters/a/conductor/lights-fragment", headers=VIEWER)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            self.case.client.get("/clusters/nope/conductor/lights-fragment", headers=VIEWER).status_code, 404
        )


class PlanTooltipLines(unittest.TestCase):
    """The plan cell's tooltip: `Backup: …` and, with an offsite target, `Offsite: …` on a second line;
    labels read the lines separated by ". "."""

    def plan(self, **over):
        from types import SimpleNamespace

        return SimpleNamespace(**{"backup": True, "storage": "pbs-a", "cadence": "daily", "problem": None, **over})

    def test_one_line_without_an_offsite_target_two_with(self):
        from app.i18n import set_language
        from app.services.conductor.page import _plan_tip

        set_language("en")
        self.addCleanup(set_language, "de")
        self.assertEqual("\n".join(_plan_tip(self.plan(), None, [])), "Backup: pbs-a")
        self.assertEqual(
            "\n".join(_plan_tip(self.plan(cadence="weekly"), "pbs-c | store-c", [])),
            "Backup: pbs-a · weekly\nOffsite: pbs-c | store-c",
        )
        set_language("de")
        self.assertEqual(
            "\n".join(_plan_tip(self.plan(), "pbs-c | store-c", [])), "Backup: pbs-a\nOffsite: pbs-c | store-c"
        )
        self.assertEqual("\n".join(_plan_tip(self.plan(backup=False), None, [])), "kein Backup")
        # a retention of the guest's own stands below the place it applies to
        own, off = {"place": "", "text": "Eigen: 7 tägliche"}, {"place": "", "text": "Eigen: 2 letzte"}
        self.assertEqual(
            _plan_tip(self.plan(), "pbs-c | store-c", [], own, off),
            ["Backup: pbs-a", "Eigen: 7 tägliche", "Offsite: pbs-c | store-c", "Eigen: 2 letzte"],
        )
