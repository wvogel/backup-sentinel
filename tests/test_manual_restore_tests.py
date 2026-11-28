"""Manually documented restore tests live in the Restore area (gated: database
tests truncate tables)."""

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
from app.web import auth
from app.web.routes_clusters import router as clusters_router
from app.web.routes_restore import router as restore_router

ADMIN = {"x-forwarded-email": "alice@example.com"}
OPERATOR = {"x-forwarded-email": "olga@example.com"}
VIEWER = {"x-forwarded-email": "bob@example.com"}

FORM = {"tested_at": "2026-11-20", "result": "passed", "recovery_type": "full", "duration_minutes": "30"}


def setUpModule() -> None:
    db.init_db()


class ManualRestoreTestsCase(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, restore_tests, restore_runs RESTART IDENTITY CASCADE")
            conn.commit()
        self.vm = {}
        for name, slug in (("Zulu", "zulu"), ("Alpha", "alpha")):
            db.create_cluster(name, slug, f"https://pve-{slug}.example.de:8006", "secret")
            cid = db.get_cluster_by_slug(slug)["id"]
            with db.connect() as conn, conn.cursor() as cur:
                for vmid, vm_name in ((200, "web"), (100, "db")):
                    cur.execute(
                        "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind)"
                        " VALUES (%s, 'n', %s, %s, 'daily') RETURNING id",
                        (cid, vmid, f"{vm_name}-{slug}"),
                    )
                    self.vm[(slug, vmid)] = cur.fetchone()["id"]
                conn.commit()
        for name, value in (("ADMINS", "alice@example.com"), ("OPERATORS", "olga@example.com")):
            patch = mock.patch.object(auth, name, auth.parse_names(value))
            patch.start()
            self.addCleanup(patch.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(restore_router)
        app.include_router(clusters_router)
        self.client = TestClient(app, follow_redirects=False)

    def count(self) -> int:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM restore_tests")
            return cur.fetchone()["n"]

    def page(self, headers: dict) -> str:
        response = self.client.get("/restore", headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.text

    def post(self, ids: list[int], headers: dict = ADMIN, **over):
        return self.client.post("/restore/manual-tests", data={**FORM, **over, "vm_id": ids}, headers=headers)

    def test_the_form_has_the_guests_of_all_clusters_grouped_and_sorted(self) -> None:
        html = self.page(ADMIN)
        self.assertIn("restore-doc-form", html)
        self.assertIn('action="/restore/manual-tests"', html)
        groups = re.findall(r'<optgroup label="([^"]+)">(.*?)</optgroup>', html, re.S)
        self.assertEqual([g[0] for g in groups], ["Alpha", "Zulu"])
        options = re.findall(r"<option value=\"\d+\">([^<]+)</option>", groups[0][1])
        self.assertEqual(options, ["db-alpha (#100)", "web-alpha (#200)"])
        self.assertIn(f'value="{self.vm[("zulu", 100)]}"', groups[1][1])

    def test_operator_sees_the_form_viewer_does_not(self) -> None:
        self.assertIn("restore-doc-form", self.page(OPERATOR))
        viewer = self.page(VIEWER)
        self.assertNotIn("restore-doc-form", viewer)
        self.assertNotIn("/restore/manual-tests", viewer)

    def test_guests_of_two_clusters_are_saved_and_audited(self) -> None:
        with mock.patch("app.web.routes_clusters.db.append_audit_event") as audit:
            response = self.post([self.vm[("alpha", 100)], self.vm[("zulu", 200)]], evidence_note="drill")
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/restore"))
        self.assertEqual(self.count(), 2)
        self.assertEqual(audit.call_count, 2)
        self.assertEqual({c.args[2] for c in audit.call_args_list}, {"alpha/100", "zulu/200"})
        self.assertTrue(all(c.args[1] == "restore_test.added" for c in audit.call_args_list))

    def test_the_success_notice_comes_back_on_the_page(self) -> None:
        response = self.client.post(
            "/restore/manual-tests",
            data={**FORM, "vm_id": [self.vm[("alpha", 100)], self.vm[("zulu", 200)]]},
            headers=ADMIN,
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("2 restore tests documented", response.text)

    def test_unknown_guest_is_404_and_nothing_is_saved(self) -> None:
        response = self.post([self.vm[("alpha", 100)], 999999])
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.count(), 0)

    def test_invalid_input_is_400_and_nothing_is_saved(self) -> None:
        ids = [self.vm[("alpha", 100)], self.vm[("zulu", 100)]]
        self.assertEqual(self.post(ids, tested_at="not a date").status_code, 400)
        self.assertEqual(self.post(ids, result="great").status_code, 400)
        self.assertEqual(self.count(), 0)

    def test_a_viewer_gets_403(self) -> None:
        self.assertEqual(self.post([self.vm[("alpha", 100)]], headers=VIEWER).status_code, 403)
        self.assertEqual(self.count(), 0)

    def test_the_old_route_still_saves_and_redirects_to_the_restore_area(self) -> None:
        response = self.client.post(
            "/clusters/alpha/restore-tests", data={**FORM, "vm_id": [self.vm[("alpha", 100)]]}, headers=ADMIN
        )
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/restore"))
        self.assertEqual(self.count(), 1)

    def test_manually_documented_tests_are_listed_on_the_restore_page(self) -> None:
        self.post([self.vm[("zulu", 200)]], evidence_note="drill from the runbook")
        html = self.page(VIEWER)
        box = html[html.index("<legend>Manually documented tests") :]
        self.assertIn("web-zulu", box)
        self.assertIn("Zulu", box)
        self.assertIn("20.11.2026", box)
        self.assertIn("evidence-table", box)

    def test_tests_that_came_from_an_automated_run_are_not_listed_as_manual(self) -> None:
        vm = self.vm[("alpha", 100)]
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO restore_tests (vm_id, tested_at, result, recovery_type, duration_minutes, created_at)"
                " VALUES (%s, '2026-11-21', 'passed', 'full', 5, now()) RETURNING id",
                (vm,),
            )
            test_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO restore_runs (vm_id, restore_test_id, status) VALUES (%s, %s, 'passed')", (vm, test_id)
            )
            conn.commit()
        html = self.page(ADMIN)
        self.assertNotIn("db-alpha</strong>", html[html.index("<legend>Manually documented tests") :])
