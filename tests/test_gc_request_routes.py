"""A GC on request in the web layer: asking (admin only, active datastores only, never beside a running GC),
taking it back, what the datastore's dialog shows and what the observer hands the planner (gated: TRUNCATEs
tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import conductor_factories as f
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.i18n import set_language
from app.services.conductor import engine, page, proposal_store
from app.web import auth
from app.web.routes_conductor import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}
PBS, STORE = f.DS_A
FORM = {"pbs": PBS, "store": STORE, "next": "/clusters/pve-a#overview"}


def setUpModule() -> None:
    db.init_db()


class Case(unittest.TestCase):
    def setUp(self) -> None:
        set_language("de")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_datastore RESTART IDENTITY CASCADE")
            cur.execute("SELECT COALESCE(max(id), 0) AS m FROM settings_audit_log")
            self.floor = cur.fetchone()["m"]
            conn.commit()
        db.set_conductor_datastore(PBS, STORE, mode="active")
        self.state = f.state([], datastores=[f.ds(last_gc_end=f.NOW - timedelta(days=1))])
        patches = (mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
                   mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations")),
                   mock.patch.object(proposal_store, "pbs_hosts", lambda *a, **k: {1: PBS}),
                   mock.patch.object(engine, "last_state", lambda: self.state))  # fmt: skip
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        self.client = TestClient(app, follow_redirects=False)

    def post(self, path: str = "", headers=ADMIN, **data):
        return self.client.post("/conductor/datastore/gc-now" + path, data=FORM | data, headers=headers)

    def asked(self):
        return db.get_conductor_datastore(PBS, STORE)["gc_requested_at"]

    def audits(self) -> list[tuple[str, str]]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT key, new_value FROM settings_audit_log WHERE id > %s ORDER BY id", (self.floor,))
            return [(r["key"], r["new_value"]) for r in cur.fetchall()]

    def test_an_admin_asks_and_takes_it_back(self) -> None:
        before = datetime.now(UTC)
        response = self.post()
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/clusters/pve-a#overview"))
        self.assertGreaterEqual(self.asked(), before)
        self.assertEqual(db.get_conductor_datastore(PBS, STORE)["mode"], "active")  # nothing else changed
        self.assertEqual(self.post("/withdraw").status_code, 303)
        self.assertIsNone(self.asked())
        self.assertEqual(self.post(next="https://elsewhere.example.com/").headers["location"], "/")  # never abroad
        self.post("/withdraw")
        self.assertEqual(self.post("/withdraw").status_code, 303)  # nothing to take back: no second entry
        self.assertEqual([key for key, _v in self.audits()], ["conductor.gc_now"] * 4)

    def test_operators_may_not(self) -> None:
        self.assertEqual(self.post(headers=OPERATOR).status_code, 403)
        self.assertIsNone(self.asked())

    def test_refused_where_backup_sentinel_does_not_conduct_or_a_gc_runs(self) -> None:
        self.state = f.state([], datastores=[f.ds()], tasks=(f.task("gc"),))
        self.assertEqual(self.post().status_code, 409)
        self.state = None  # before the first tick nothing is known to run
        db.set_conductor_datastore(PBS, STORE, mode="dry_run")
        self.assertEqual(self.post().status_code, 409)
        self.assertIsNone(self.asked())
        self.assertEqual(self.post(pbs="pbs-unknown.example.com").status_code, 404)

    def test_the_dialog_box_follows_the_request(self) -> None:
        row = db.get_conductor_datastore(PBS, STORE)
        self.assertIsNone(page._gc_now(row | {"mode": "dry_run"}, None))
        idle = page._gc_now(row, {"last": f.NOW, "running": False, "next": None, "hold": None, "requested": None})
        self.assertEqual((idle["asked"], idle["wait"], idle["last"]), (None, None, f.NOW))
        self.post()
        row = db.get_conductor_datastore(PBS, STORE)
        fresh = page._gc_now(row, {"last": f.NOW, "running": False, "requested": None, "wait": None})
        self.assertEqual((fresh["asked"], fresh["wait"]), (row["gc_requested_at"], None))  # the tick is older
        seen = page._gc_now(row, {"last": f.NOW, "requested": row["gc_requested_at"], "wait": "verify"})
        self.assertEqual(seen["wait"], "verify")
        done = page._gc_now(row, {"last": datetime.now(UTC) + timedelta(minutes=1), "requested": None})
        self.assertIsNone(done["asked"])  # a GC ended after it: fulfilled
        old = row | {"gc_requested_at": datetime.now(UTC) - timedelta(hours=25)}
        self.assertIsNone(page._gc_now(old, {"last": f.NOW})["asked"])  # expired
