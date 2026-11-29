"""Stage 4: the route switch's web routes - admin only, audited, `active` never through the form."""

import os
import unittest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.web import auth
from app.web.routes_conductor_offsite import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
VIEWER = {"x-forwarded-email": "bob@example.com"}

ROUTE = {"src_host": "pbs-berlin.example.com", "src_store": "nas-a", "src_ns": "", "dst_host":
         "pbs-frankfurt.example.com", "dst_store": "nas-off", "dst_ns": "", "remote_name": "berlin"}  # fmt: skip


@pytest.fixture
def client():
    db.init_db()
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("TRUNCATE conductor_route, conductor_route_jobs RESTART IDENTITY CASCADE")
        conn.commit()
    with (
        mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
        mock.patch.object(auth, "OPERATORS", auth.parse_names("")),
    ):
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        yield TestClient(app)


def _post(client, path, data, headers=ADMIN):
    return client.post(path, data=data, headers=headers, follow_redirects=False)


def test_the_route_form_cannot_set_active(client) -> None:
    rid = db.upsert_conductor_route(**ROUTE)
    assert _post(client, f"/conductor/route/{rid}/mode", {"mode": "active"}).status_code == 400
    assert db.get_conductor_route(rid)["mode"] == "off"
    assert _post(client, f"/conductor/route/{rid}/mode", {"mode": "dry_run", "next": "/settings"}).status_code == 303
    assert db.get_conductor_route(rid)["mode"] == "dry_run"
    db.set_route_mode(rid, "active")
    assert _post(client, f"/conductor/route/{rid}/mode", {"mode": "off"}).status_code == 400
    assert db.get_conductor_route(rid)["mode"] == "active"
    assert _post(client, "/conductor/route/999/mode", {"mode": "off"}).status_code == 404


def test_route_switch_routes_are_admin_only_and_audited(client) -> None:
    rid = db.upsert_conductor_route(**ROUTE)
    for method, path in (("POST", f"/conductor/route/{rid}/mode"), ("POST", f"/conductor/route/{rid}/activate"),
                         ("POST", f"/conductor/route/{rid}/hand-back"),
                         ("GET", f"/conductor/route/{rid}/activate-preview")):  # fmt: skip
        assert auth.required_role(method, path) == "admin", path
    assert _post(client, f"/conductor/route/{rid}/mode", {"mode": "dry_run"}, VIEWER).status_code == 403
    assert _post(client, f"/conductor/route/{rid}/hand-back", {}, VIEWER).status_code == 403
    assert client.get(f"/conductor/route/{rid}/activate-preview", headers=VIEWER).status_code == 403
    assert db.get_conductor_route(rid)["mode"] == "off"
    _post(client, f"/conductor/route/{rid}/mode", {"mode": "dry_run"})
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT new_value FROM settings_audit_log WHERE key = 'conductor.route_mode' ORDER BY id")
        rows = cur.fetchall()
    assert rows[-1]["new_value"] == "off -> dry_run"
