"""Routes of a cluster's active operation (stage 3): activate, hand back, pause, stop, continue, the preview; and
that the cluster form can neither set nor leave `active` (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import UTC, datetime
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.services.conductor import cluster_takeover, observer
from app.web import auth
from app.web.routes_conductor import router as settings_router
from app.web.routes_conductor_backup import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}


def setUpModule() -> None:
    db.init_db()


class RoutesCase(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_switches, conductor_cluster, conductor_takeover RESTART IDENTITY"
                        " CASCADE")  # fmt: skip
            cur.execute("SELECT COALESCE(max(id), 0) AS m FROM settings_audit_log")
            self.floor = cur.fetchone()["m"]
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.com:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.set_conductor_cluster(self.cid, mode="dry_run")
        for p in (mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
                  mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations"))):  # fmt: skip
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        app.include_router(settings_router)
        self.client = TestClient(app, follow_redirects=False)

    def post(self, path: str, data=None, headers=ADMIN):
        return self.client.post(f"/clusters/pve-berlin/conductor/{path}", data=data or {}, headers=headers)

    def audits(self) -> list[tuple[str, str]]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT key, new_value FROM settings_audit_log WHERE id > %s ORDER BY id", (self.floor,))
            return [(r["key"], r["new_value"]) for r in cur.fetchall()]


class Switches(RoutesCase):
    def test_cluster_stop_and_continue_reach_the_planner(self) -> None:
        self.assertEqual(self.post("stop").status_code, 303)
        clusters, _nodes = observer.cluster_switches(datetime.now(UTC))
        self.assertEqual(clusters[self.cid], (None, True))
        self.assertEqual(self.post("continue").status_code, 303)
        self.assertEqual(observer.cluster_switches(datetime.now(UTC))[0], {})
        self.assertEqual([k for k, _v in self.audits()], ["conductor.cluster_switch", "conductor.cluster_switch"])

    def test_pause_minutes_are_bounded(self) -> None:
        for minutes in ("14", "1441", "x"):
            self.assertEqual(self.post("pause", {"minutes": minutes}).status_code, 400, minutes)
        self.assertEqual(self.post("pause", {"minutes": "60"}).status_code, 303)
        (row,) = [r for r in db.list_switches() if r["scope"] == "cluster"]
        self.assertEqual((row["key"], row["state"]), (str(self.cid), "pause"))
        self.post("stop")
        self.assertEqual(self.post("pause", {"minutes": "60"}).status_code, 409)  # a stop is not replaced by a pause

    def test_audit_names_old_and_new(self) -> None:
        self.post("stop")
        ((key, _details),) = self.audits()
        self.assertEqual(key, "conductor.cluster_switch")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT old_value, new_value FROM settings_audit_log WHERE id > %s", (self.floor,))
            row = cur.fetchone()
        self.assertEqual(row["old_value"], "pve-berlin")
        self.assertEqual(row["new_value"], "running -> stop")

    def test_operators_and_viewers_may_not(self) -> None:
        for path in ("stop", "continue", "activate", "hand-back"):
            self.assertEqual(self.post(path, headers=OPERATOR).status_code, 403, path)
        self.assertEqual(self.client.get("/clusters/pve-berlin/conductor/activate-preview", headers=OPERATOR).status_code,
                         403)  # fmt: skip


class TakeRoutes(RoutesCase):
    def test_activate_passes_the_confirmed_pairs(self) -> None:
        with mock.patch.object(cluster_takeover, "take", return_value=cluster_takeover.TakeResult(done=True)) as take:
            response = self.post("activate", {"confirm_dropped": ["101@pbs-b", "102@pbs-a"]})
        self.assertEqual(response.status_code, 303)
        self.assertIn("cluster_takeover=active", response.headers["location"])
        self.assertTrue(response.headers["location"].endswith("#cluster-active"))  # the box, in the tab "Betrieb"
        self.assertEqual(sorted(take.call_args.kwargs["confirmed"]), ["101@pbs-b", "102@pbs-a"])

    def test_a_busy_take_is_409(self) -> None:
        with mock.patch.object(cluster_takeover, "take", return_value=cluster_takeover.TakeResult(error="busy")):
            self.assertEqual(self.post("activate").status_code, 409)

    def test_hand_back(self) -> None:
        result = cluster_takeover.HandBackResult(done=True)
        with mock.patch.object(cluster_takeover, "hand_back", return_value=result):
            location = self.post("hand-back").headers["location"]
        self.assertIn("handed_back", location)
        self.assertTrue(location.endswith("#cluster-active"))


class ClusterForm(RoutesCase):
    def test_the_cluster_form_cannot_set_or_leave_active(self) -> None:
        url = "/clusters/pve-berlin/conductor/cluster"
        self.assertEqual(self.client.post(url, data={"mode": "active"}, headers=ADMIN).status_code, 400)
        db.set_conductor_cluster(self.cid, mode="active")
        for mode in ("off", "dry_run"):
            self.assertEqual(self.client.post(url, data={"mode": mode}, headers=ADMIN).status_code, 400, mode)
        self.assertEqual(db.get_conductor_cluster(self.cid)["mode"], "active")
        self.assertEqual(self.client.post(url, data={"mode": "active", "start_time": "19:00"}, headers=ADMIN).status_code,
                         303)  # the form posting the shown value changes the rest only  # fmt: skip
        self.assertEqual(db.get_conductor_cluster(self.cid)["mode"], "active")


class PreviewRender(RoutesCase):
    def test_the_preview_renders_targets_dropped_pairs_and_emergency_jobs(self) -> None:
        from app.services.conductor import emergency_backup
        from app.services.conductor.readiness import Check

        cov = cluster_takeover.Coverage(
            [cluster_takeover.GuestTarget(100, "web", "pbs-a", "pbs-frankfurt | nas-x1-volume1", "daily"),
             cluster_takeover.GuestTarget(101, "tmpl", None, "", "daily")],
            [cluster_takeover.Dropped(100, "web", "pbs-b", "backup-b", "second_target")],
        )  # fmt: skip
        pv = cluster_takeover.Preview(
            [Check("pve_rights", True, "Rights", "ok", "")],
            [{"id": "backup-a", "schedule": "21:00", "storage": "pbs-a"}],
            cov,
            [cluster_takeover.OwnerWarning("pbs-a", "pbs-a: owner cannot be checked.")],
            [emergency_backup.WantedJob("bs-emg-d-0123456789", "pbs-a", "daily", True, (), (101,), "")],
            None,
        )
        with mock.patch.object(cluster_takeover, "preview", return_value=pv):
            response = self.client.get("/clusters/pve-berlin/conductor/activate-preview", headers=ADMIN)
        self.assertEqual(response.status_code, 200, response.text[:500])
        html = response.text
        for needle in ('value="100@pbs-b"', "js-cluster-confirm-all", "backup-a", "bs-emg-d-0123456789",
                       "owner cannot be checked", 'action="/clusters/pve-berlin/conductor/activate"', " disabled"):  # fmt: skip
            self.assertIn(needle, html)

    def test_the_cluster_page_shows_the_box(self) -> None:
        from app.main import app

        db.set_conductor_cluster(self.cid, mode="active")
        client = TestClient(app)
        html = client.get("/clusters/pve-berlin", headers=ADMIN).text
        self.assertIn('id="cluster-active"', html)
        self.assertIn("/clusters/pve-berlin/conductor/stop", html)
        self.assertIn("conductor-cluster-handback", html)
