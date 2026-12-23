"""The restore page shows why the conductor holds a queued restore test (stage 5): one muted line, no new
form or button. DB-gated (truncates tables). Neutral names only."""

import os
import re
import unittest
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, db_restore
from app.i18n import set_language
from app.services.conductor import restore_gate
from app.web import auth
from app.web.routes_restore import router as restore_router

VIEWER = {"x-forwarded-email": "bob@example.com"}


def setUpModule() -> None:
    db.init_db()


class RestorePageGate(unittest.TestCase):
    def setUp(self) -> None:
        set_language("de")
        restore_gate.reset()
        self.addCleanup(restore_gate.reset)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, restore_runs RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.com:8006", "secret")
        cid = db.get_cluster_by_slug("pve-berlin")["id"]
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'n', 100, 'web', 'daily')"
                " RETURNING id",
                (cid,),
            )
            self.vm_id = cur.fetchone()["id"]
            conn.commit()
        for name, value in (("ADMINS", "alice@example.com"), ("OPERATORS", "")):
            patch = mock.patch.object(auth, name, auth.parse_names(value))
            patch.start()
            self.addCleanup(patch.stop)
        from app.web import routes_restore

        for target, value in ((routes_restore.restore_config, "load"), (routes_restore, "_refresh_host_view")):
            patch = mock.patch.object(target, value, return_value={"api_url": "https://restore.example.com:8006"})
            patch.start()
            self.addCleanup(patch.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(restore_router)
        self.client = TestClient(app, follow_redirects=False)

    def row(self, run_id: int) -> str:
        response = self.client.get("/restore", headers=VIEWER)
        self.assertEqual(response.status_code, 200)
        return re.search(rf'<tr data-run-id="{run_id}".*?</tr>', response.text, re.S).group(0)

    def test_a_queue_note_leaves_the_host_graphs_alone(self) -> None:
        """The note's PBS host must not take the place of the restore host's view: the page lost its
        storage graph (or the whole row) as soon as a queued run had a note."""
        from app.web import routes_restore

        store = {"storage": "restore-a", "type": "lvmthin", "images": True, "disk_class": "nvme"}
        view = {"host": {"stores": [store]}, "host_pbs": [], "vm_locations": []}
        snap = {"at": routes_restore.time.monotonic(), "data": view, "error": None}
        with mock.patch.dict(routes_restore._host_view, snap):
            run_id = db_restore.create_run(self.vm_id)
            for pbs in ("pbs-a.example.com", ""):
                answer = restore_gate.GateAnswer(
                    hold=True, reason="restore_wait_gc", mode="active", group=(pbs, "store-a", "", "vm/100")
                )
                with restore_gate._lock:
                    restore_gate._answers[run_id] = answer
                page = self.client.get("/restore", headers=VIEWER).text
                self.assertIn("run-queue-note", page)
                # the chips say it all: no tooltip repeating them (it was headed by the column's filter menu)
                self.assertNotIn('run-queue-note is-task" data-tooltip', page)
                self.assertIn('data-metric="store" data-name="restore-a"', page)
                self.assertIn('data-metric="net"', page)

    def test_queued_run_shows_the_conductors_reason(self) -> None:
        run_id = db_restore.create_run(self.vm_id)
        before = self.row(run_id)
        self.assertNotIn("run-queue-note", before)
        answer = restore_gate.GateAnswer(
            hold=True, reason="restore_wait_gc", mode="active", group=("pbs-a.example.com", "store-a", "", "vm/100")
        )
        with restore_gate._lock:
            restore_gate._answers[run_id] = answer
        after = self.row(run_id)
        self.assertIn("Wartet auf den Ablauf: GC läuft auf pbs-a.example.com | store-a", after)
        self.assertIn('class="muted run-queue-note"', after)
        # no new form or button in the row: only the existing delete form of a queued run
        self.assertEqual(after.count("<form"), before.count("<form"))
        self.assertEqual(after.count("<button"), before.count("<button"))
        self.assertNotIn("<a ", after.split("run-queue-note", 1)[1].split("</div>", 1)[0])
