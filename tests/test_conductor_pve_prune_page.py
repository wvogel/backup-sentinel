"""Task 9c on the pages: the warning box (admins and operators), the marker at the Run tab (every role) and the
line in the cluster's card on the start page (gated: database tests truncate tables)."""

import os
import unittest
from pathlib import Path
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase

from app import db
from app.services import proxmox
from app.web import auth

OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}


def setUpModule() -> None:
    db.init_db()


class PvePrunePage(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_takeover RESTART IDENTITY")  # what the switch-off remembers
            conn.commit()
        patch = mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations"))
        patch.start()
        self.addCleanup(patch.stop)

    def prunes(self) -> None:
        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-last=3"}])
        )

    def test_admin_and_operator_see_the_box_viewers_the_marker_only(self) -> None:
        self.prunes()
        for headers in (ADMIN, OPERATOR):
            html = self.page(headers)
            self.assertIn('<fieldset class="dash-section pve-prune-box" id="pve-prune">', html)
            self.assertIn("PVE prunes by itself", html)
            self.assertIn("Storage pbs-a", html)
            self.assertIn("keep-last=3", html)
            self.assertIn("vm103 (103)", html)  # the guest of the job writing to pbs-a
            self.assertIn("{% block", Path("templates/_pve_prune.html").read_text())  # the place for task 9d's button
        html = self.page(VIEWER)
        self.assertNotIn("pve-prune-box", html)
        self.assertIn('class="tab-marker tab-marker-pve"', html)
        # On the tab "Bereitschaft", with the start page card's line for the viewer (the box is not theirs).
        from test_cluster_tabs import panel

        self.assertRegex(html, r'data-tab="run-readiness"[^>]*>[^<]*<span class="tab-marker tab-marker-pve"')
        readiness = panel(html, "run-readiness")
        self.assertIn('<div id="pve-prune">', readiness)
        self.assertIn("PVE prunes by itself: 1 storage/job", readiness)
        self.assertNotIn("Only admins", readiness)

    def test_nothing_without_a_pve_retention(self) -> None:
        html = self.page(ADMIN)
        self.assertNotIn("pve-prune-box", html)
        self.assertNotIn("tab-marker-pve", html)

    def test_the_start_page_card_has_one_line(self) -> None:
        from app.web.routes_dashboard import router as dashboard

        self.client.app.include_router(dashboard)
        self.prunes()
        response = self.client.get("/", headers=ADMIN)
        self.assertIn("PVE prunes by itself: 1 storage/job", response.text)

    def test_the_start_page_marks_a_cluster_switched_to_active_with_a_shield(self) -> None:
        from app.web.routes_dashboard import router as dashboard

        self.client.app.include_router(dashboard)
        self.assertNotIn("conducted-shield", self.client.get("/", headers=ADMIN).text)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conductor_cluster (cluster_id, mode) VALUES (%s, 'active') "
                "ON CONFLICT (cluster_id) DO UPDATE SET mode = 'active'",
                (self.cid,),
            )
            conn.commit()
        self.addCleanup(self._mode_off)
        html = self.client.get("/", headers=ADMIN).text
        self.assertIn('class="conducted-shield" role="img"', html)
        self.assertIn("Backup Sentinel conducts this cluster", html)

    def _mode_off(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE conductor_cluster SET mode = 'off' WHERE cluster_id = %s", (self.cid,))
            conn.commit()
