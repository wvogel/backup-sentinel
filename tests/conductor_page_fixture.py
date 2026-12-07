"""A cluster with PBS storages, a route, guests and jobs, and a client for the
cluster page (shared by the DB-gated page tests; no tests of its own)."""

import re
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.i18n import set_language
from app.services import topology_store
from app.services.conductor import backup_exec, cluster_takeover
from app.web import (
    activity,  # noqa: F401  (registers the pbs_activity template global)
    auth,
)
from app.web.routes_clusters import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
VIEWER = {"x-forwarded-email": "bob@example.com"}


class ClusterPageCase(unittest.TestCase):
    """Cluster `a` (admin alice): guests 100-103 on node-a, PBS storages pbs-a/pbs-b,
    route `self.route`, default target pbs-a, mode dry_run."""

    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, "de")
        # What earlier tests left in memory about "cluster 1" (a refused takeover, held targets): the id is given
        # again below. Only a run of all tests in one process ever met it (GitHub's CI).
        backup_exec.reset()
        cluster_takeover.reset()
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
            cur.execute(
                "INSERT INTO nodes (cluster_id, name, status) VALUES (%s, 'node-a', 'online'), (%s, 'node-b', 'online')",
                (self.cid, self.cid),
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
