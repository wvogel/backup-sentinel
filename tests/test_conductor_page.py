"""The conductor settings on the cluster page (gated: database tests truncate tables)."""

import os
import re
import unittest
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.i18n import set_language
from app.services import topology_store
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
            '<span class="conductor-line">→&nbsp;pbs-c.example.de/store-c</span>',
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
        self.assertEqual(html.count('class="topo-gear"'), 2)
        self.assertEqual(html.count('class="log-dialog conductor-dialog conductor-ds-dialog"'), 2)
        self.assertIn('name="pbs_host" value="pbs-a.example.de"', html)
        self.assertIn('action="/conductor/route/', html)
        self.assertIn("Slow datastore (only 1 heavy task at a time)", html)

    def test_the_header_and_row_cells_line_up(self) -> None:
        for headers, extra in ((ADMIN, 1), (VIEWER, 0)):
            html = self.page(headers)
            head = re.search(r"<thead>.*?</thead>", html, re.S).group(0)
            self.assertEqual(len(re.findall(r"<th[ >]", head)), 10 + extra)
            self.assertEqual(len(re.findall(r"<td[ >]", self.row(html, 100))), 10 + extra)

    def test_viewer_sees_the_column_read_only_when_the_conductor_is_on(self) -> None:
        html = self.page(VIEWER)
        self.assertIn("Backup → Offsite", html)
        self.assertIn("pbs-c.example.de/store-c", html)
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
            return re.search(r'value="([^"]*)"', tag).group(1), re.search(r'placeholder="([^"]*)"', tag).group(1)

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
        self.assertIn("Empty fields use the default (shown in grey).", dialog)

    def test_a_stale_default_target_stays_visible_in_the_select(self) -> None:
        db.set_conductor_cluster(self.cid, default_storage="gone")
        self.assertIn('<option value="gone" selected>gone (no longer exists)</option>', self.page(ADMIN))

    def test_german_wording(self) -> None:
        set_language("de")
        html = self.page(ADMIN)
        for text in (
            "<legend>Ablauf</legend>",
            "kein Backup",
            "Trockenlauf",
            "Langsamer Datastore (nur 1 schwerer Vorgang gleichzeitig)",
        ):
            self.assertIn(text, html)
