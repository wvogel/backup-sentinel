"""Task 9d on the page and through the routes: the button "In PVE abstellen" in each card of the box "PVE prunt
selbst" (admins; disabled with the reason while a right is missing or unreadable), its confirm box, the card
states after the write and after a human switched it on again, restore, the roles of both routes, the audit, and
the offer in a datastore's hand-back dialog. Against tests/fake_pve.py (gated: database tests truncate tables)."""

import html as html_lib
import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import pytest
from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase
from fake_pve import FakePve

from app import db
from app.services import proxmox
from app.services.conductor import pve_retention, takeover_view
from app.web import auth
from app.web.routes_conductor import router as conductor_router

OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}
PVE_HOST = "pve-a.example.de"


def setUpModule() -> None:
    db.init_db()


class PveRetentionPage(ClusterPageCase):
    @pytest.fixture(autouse=True)
    def _monkeypatch(self, monkeypatch):
        self.monkeypatch = monkeypatch

    def setUp(self) -> None:
        super().setUp()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_takeover RESTART IDENTITY")
            cur.execute("SELECT coalesce(max(id), 0) AS n FROM settings_audit_log")
            self.audit_start = cur.fetchone()["n"]
            conn.commit()
        patch = mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations"))
        patch.start()
        self.addCleanup(patch.stop)
        self.client.app.include_router(conductor_router)
        pve_retention.reset_rights()
        self.addCleanup(pve_retention.reset_rights)
        db.finalize_cluster_registration(
            {"cluster_slug": "a", "api_user": "backup-sentinel@pve", "token_id": "a-collector",
             "token_secret": "s3cret", "fingerprint": "x"}
        )  # fmt: skip
        self.stored("keep-last=3")
        self.fake = FakePve(PVE_HOST)
        self.fake.add_storage("pbs-a", "pbs", datastore="store-a", **{"prune-backups": "keep-last=3"})
        self.fake.patch(self.monkeypatch)

    def page(self, headers: dict, query: str = "") -> str:
        return html_lib.unescape(super().page(headers, query))

    def asked_pve(self) -> int:
        """How many calls the PAGE made to PVE. Not counted: the running-backup refresh a page load starts in the
        background (`proxmox_progress._peek`, GET /nodes/<node>/tasks) - it finishes whenever it likes, also
        between two counts (a CI run failed on exactly that, 2026-12-06)."""
        return len([c for c in self.fake.calls if not re.fullmatch(r"/nodes/[^/]+/tasks", c[1])])

    def stored(self, text: str) -> None:
        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": text}])
        )

    def synced(self, at: datetime) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE clusters SET last_pve_sync_success_at = %s WHERE id = %s", (at, self.cid))
            conn.commit()

    def post(self, path: str, data: dict, headers: dict = ADMIN):
        return self.client.post(path, data=data, headers=headers, follow_redirects=False)

    def off(self, headers: dict = ADMIN):
        return self.post(
            "/conductor/pve-retention/off", {"cluster": "a", "kind": "storage", "id": "pbs-a", "next": "/clusters/a#run"},
            headers,
        )  # fmt: skip

    def audit(self, event: str) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM settings_audit_log WHERE key = %s AND id > %s ORDER BY id", (event, self.audit_start)
            )
            return [dict(r) for r in cur.fetchall()]

    def card(self, html: str) -> str:
        return re.search(r'<fieldset class="dash-section pve-prune-box.*?</fieldset>', html, re.S).group(0)

    # ----- the button -----------------------------------------------------------------

    def test_admins_get_the_button_and_its_confirm_box_operators_do_not(self) -> None:
        html = self.page(ADMIN)
        box = self.card(html)
        self.assertIn('data-open-dialog="pve-off-storage-pbs_2da"', box)
        self.assertNotIn("disabled", re.search(r"<button[^>]*pve-retention-off[^>]*>", box).group(0))
        dialog = re.search(r'<dialog[^>]*id="pve-off-storage-pbs_2da".*?</dialog>', html, re.S).group(0)
        self.assertIn('action="/conductor/pve-retention/off"', dialog)
        self.assertIn('name="kind" value="storage"', dialog)
        self.assertIn("today (all rules)", dialog)
        self.assertIn("afterwards (without this PVE rule)", dialog)
        self.assertIn("afterwards nothing prunes there any more", dialog)  # no other rule prunes store-a
        self.assertIn("The rights are checked on the click.", box)  # a cold cache: the page does not wait on PVE
        pve_retention.wait_for_rights()
        self.assertTrue([c for c in self.fake.calls if c[1] == "/access/permissions"])  # asked in the background
        pve_retention.reset_rights()
        asked = self.asked_pve()
        html = self.page(OPERATOR)
        self.assertIn("pve-prune-box", html)
        self.assertNotIn("pve-retention-off", html)
        self.assertNotIn('id="pve-off-storage-pbs_2da"', html)
        self.assertEqual(self.asked_pve(), asked)  # an operator's page asks PVE nothing

        def box_of(page: str) -> str:
            return re.search(r'<fieldset class="dash-section pve-prune-box.*?</fieldset>', page, re.S).group(0)

        self.assertIn("Only admins can switch this off in PVE.", box_of(html))  # why there is no button
        self.assertNotIn("Only admins can switch this off in PVE.", box_of(self.page(ADMIN)))

    def test_a_missing_right_disables_the_button_with_the_reason(self) -> None:
        self.fake.permissions["/storage"] = {"Datastore.Audit": 1}
        self.page(ADMIN)  # the first page fills the rights cache in the background
        pve_retention.wait_for_rights()
        html = self.page(ADMIN)
        button = re.search(r"<button[^>]*pve-retention-off[^>]*>", html).group(0)
        self.assertIn("disabled", button)
        self.assertIn(
            "Backup Sentinel's token lacks Datastore.Allocate on /storage – proxmox-bootstrap.sh --conductor", html
        )
        self.assertNotIn('<dialog class="log-dialog conductor-dialog pve-retention-dialog"', html)

    def test_rights_that_cannot_be_read_disable_it_as_well(self) -> None:
        self.fake.deny("/access")
        self.page(ADMIN)
        pve_retention.wait_for_rights()
        html = self.page(ADMIN)
        self.assertIn("disabled", re.search(r"<button[^>]*pve-retention-off[^>]*>", html).group(0))
        self.assertIn("The rights of Backup Sentinel's token cannot be read", html)

    # ----- the routes ------------------------------------------------------------------

    def test_both_routes_are_admin_only(self) -> None:
        for headers in (VIEWER, OPERATOR):
            self.assertEqual(self.off(headers).status_code, 403)
            response = self.post("/conductor/pve-retention/restore", {"takeover_id": "1", "next": "/"}, headers)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.fake.writes(), [])

    def test_switch_off_restore_and_the_card_states(self) -> None:
        self.synced(datetime.now(UTC) - timedelta(hours=1))
        response = self.off()
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/clusters/a?pve=off&pve_what=storage%3Apbs-a#run")
        self.assertEqual(self.fake.storages["pbs-a"]["prune-backups"], "keep-all=1")
        (entry,) = self.audit("conductor.pve_retention_off")
        self.assertEqual(entry["actor"], "alice@example.com")
        self.assertIn("keep-last=3 -> keep-all=1", entry["new_value"])
        html = self.page(ADMIN, "?pve=off&pve_what=storage%3Apbs-a")
        box = self.card(html)
        self.assertIn("Switched off in PVE: Storage pbs-a now keeps every backup.", box)
        self.assertIn("PVE's retention (switched off by Backup Sentinel)", box)  # no warning left: the off-only box
        self.assertIn("switched off in PVE on", box)
        self.assertIn("by alice@example.com – the next PVE sync confirms it", box)
        self.assertIn("before: keep-last=3", box)
        self.assertIn('action="/conductor/pve-retention/restore"', box)
        self.assertNotIn("tab-marker-pve", html)  # nothing prunes: no marker
        # a human switches it on again; the sync stores it
        self.fake.storages["pbs-a"]["prune-backups"] = "keep-daily=7"
        self.stored("keep-daily=7")
        self.synced(datetime.now(UTC) + timedelta(minutes=5))
        box = self.card(self.page(ADMIN))
        self.assertIn("was switched on again in PVE (switched off by Backup Sentinel on", box)
        self.assertIn('data-open-dialog="pve-off-storage-pbs_2da"', box)  # the button again
        # switched off again, then restored: the value the human set LAST comes back, and the box says so
        self.off()
        (row,) = db.list_pve_retention(self.cid)
        self.assertIn("before: keep-daily=7", self.card(self.page(ADMIN)))
        response = self.post(
            "/conductor/pve-retention/restore", {"takeover_id": str(row["id"]), "next": "/clusters/a#run"}
        )
        self.assertEqual(response.headers["location"], "/clusters/a?pve=restored&pve_what=storage%3Apbs-a#run")
        self.assertEqual(self.fake.storages["pbs-a"]["prune-backups"], "keep-daily=7")
        self.assertEqual(db.list_pve_retention(self.cid), [])
        self.assertIn("keep-all=1 -> keep-daily=7", self.audit("conductor.pve_retention_restore")[0]["new_value"])
        self.assertIn(
            "PVE's retention restored: Storage pbs-a.", self.page(ADMIN, "?pve=restored&pve_what=storage%3Apbs-a")
        )

    def test_a_bad_restore_request_is_a_400(self) -> None:
        response = self.post("/conductor/pve-retention/restore", {"takeover_id": "x", "next": "/"})
        self.assertEqual(response.status_code, 400)

    def test_a_forged_notice_names_no_foreign_text(self) -> None:
        html = self.page(ADMIN, "?pve=off&pve_what=storage%3A%3Cscript%3E")
        self.assertIn("Switched off in PVE: the object now keeps every backup.", html)
        self.assertNotIn("<script>", self.card(html))

    # ----- hand back --------------------------------------------------------------------

    def test_the_hand_back_offers_to_restore_it(self) -> None:
        self.off()
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="active")
        html = self.page(ADMIN)
        dialog = re.search(r'<dialog[^>]*id="conductor-handback-[^"]*".*?</dialog>', html, re.S)
        self.assertIsNotNone(dialog, "the hand-back dialog of store-a")
        self.assertIn("Restore PVE's retention", dialog.group(0))
        self.assertIn("A · Storage pbs-a", dialog.group(0))
        notice = takeover_view.notice({"takeover": "handed_back", "ds": "pbs-a.example.de/store-a"})
        self.assertIn("PVE's retention is still switched off: A · Storage pbs-a", notice["msg"])
        self.assertEqual(self.fake.storages["pbs-a"]["prune-backups"], "keep-all=1")  # never automatic
