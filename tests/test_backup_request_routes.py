"""Backups on request in the web layer: asking (admin only, the refusals, now / tonight), withdrawing, ending a
protection, and what the guest's box shows (gated: TRUNCATEs tables)."""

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
from app.services.conductor import backup_request, engine
from app.web import auth
from app.web.routes_clusters import router as cluster_router
from app.web.routes_conductor_backup import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}
PBS, STORE = f.DS_A
BASE = "/clusters/pve-a/conductor/guest/100/backup-now"


def setUpModule() -> None:
    db.init_db()


class Case(unittest.TestCase):
    def setUp(self) -> None:
        set_language("de")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_cluster, conductor_datastore, conductor_tasks,"
                        " conductor_backup_requests RESTART IDENTITY CASCADE")  # fmt: skip
            cur.execute("SELECT COALESCE(max(id), 0) AS m FROM settings_audit_log")
            self.floor = cur.fetchone()["m"]
            conn.commit()
        db.create_cluster("pve-a", "pve-a", "https://pve-a.example.com:8006", "secret")
        self.cluster = db.get_cluster_by_slug("pve-a")
        self.cid = self.cluster["id"]
        db.set_conductor_cluster(self.cid, mode="active")
        db.set_conductor_datastore(PBS, STORE, mode="active")
        self.state = f.state([f.guest(100, cluster_id=self.cid), f.guest(101, cluster_id=self.cid, backup=False),
                              f.guest(102, cluster_id=self.cid, target=False)],
                             clusters=[f.cluster(self.cid)])  # fmt: skip
        patches = (mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
                   mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations")),
                   mock.patch.object(engine, "last_state", lambda: self.state))  # fmt: skip
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        app.include_router(cluster_router)
        self.client = TestClient(app, follow_redirects=False)

    def post(self, path: str = BASE, data=None, headers=ADMIN):
        return self.client.post(path, data=data or {}, headers=headers)

    def audits(self) -> list[str]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT key FROM settings_audit_log WHERE id > %s ORDER BY id", (self.floor,))
            return [r["key"] for r in cur.fetchall()]

    def only(self) -> dict:
        (row,) = db.open_backup_requests(self.cid)
        return row


class Asking(Case):
    def test_an_admin_queues_a_backup_with_comment_and_days(self) -> None:
        response = self.post(data={"run": "now", "protect": "days", "protect_days": "14", "vm_id": "7",
                                   "comment": "  before the\tupdate \n 4.2 "})  # fmt: skip
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/clusters/pve-a?vm=7#overview")
        row = self.only()
        self.assertEqual((row["vmid"], row["run"], row["protect_days"], row["comment"], row["requested_by"]),
                         (100, "now", 14, "before the update 4.2", "alice@example.com"))  # fmt: skip
        self.assertEqual(row["expires_at"] - row["requested_at"], timedelta(hours=24))
        self.assertEqual(self.audits(), ["conductor.backup_requested"])

    def test_defaults_are_now_and_seven_days_and_none_means_none(self) -> None:
        self.post()
        self.assertEqual((self.only()["run"], self.only()["protect_days"]), ("now", 7))
        db.end_backup_request(self.only()["id"], outcome="withdrawn", at=datetime.now(UTC))
        self.post(data={"protect": "none", "protect_days": "30"})
        self.assertEqual(self.only()["protect_days"], 0)

    def test_days_are_bounded(self) -> None:
        for days in ("0", "366", "x", "-1"):
            self.assertEqual(self.post(data={"protect_days": days}).status_code, 400, days)
        self.assertEqual(self.post(data={"run": "tomorrow"}).status_code, 400)
        self.assertEqual(db.open_backup_requests(self.cid), [])

    def test_operators_may_not(self) -> None:
        self.assertEqual(self.post(headers=OPERATOR).status_code, 403)
        self.assertEqual(db.open_backup_requests(self.cid), [])

    def test_refusals(self) -> None:
        def refused(vmid: int = 100, **data) -> str:
            location = self.post(f"/clusters/pve-a/conductor/guest/{vmid}/backup-now", data).headers["location"]
            return location.partition("backup_refused=")[2].partition("#")[0]

        self.assertEqual(refused(101), "excluded")
        self.assertEqual(refused(102), "no_target")
        self.assertEqual(refused(999), "guest_gone")
        db.set_conductor_datastore(PBS, STORE, mode="dry_run")
        self.assertEqual(refused(), "datastore_off")
        self.assertEqual(refused(comment="x", protect="none"), "datastore_off")
        self.assertEqual(refused(protect="none"), "")  # nothing to write on the datastore: allowed
        self.assertEqual(refused(protect="none"), "open_request")
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.assertEqual(refused(protect="none"), "cluster_off")
        self.assertEqual(self.audits(), ["conductor.backup_requested"])

    def test_tonight_is_for_the_coming_night_and_now_while_the_night_is_open(self) -> None:
        with mock.patch.object(backup_request, "_night", return_value=(False, T_NIGHT, T_NIGHT + timedelta(hours=11))):
            self.post(data={"run": "night"})
        row = self.only()
        self.assertEqual((row["run"], row["not_before"], row["expires_at"]),
                         ("night", T_NIGHT, T_NIGHT + timedelta(hours=11)))  # fmt: skip
        db.end_backup_request(row["id"], outcome="withdrawn", at=datetime.now(UTC))
        with mock.patch.object(backup_request, "_night", return_value=(True, T_NIGHT, T_NIGHT + timedelta(hours=11))):
            self.post(data={"run": "night"})
        self.assertEqual(self.only()["run"], "now")


T_NIGHT = datetime(2030, 1, 1, 19, 0, tzinfo=UTC)


class Afterwards(Case):
    def test_withdraw_only_while_nothing_runs_and_only_the_guests_own(self) -> None:
        self.post()
        rid = self.only()["id"]
        self.assertEqual(self.post(f"/clusters/pve-a/conductor/guest/101/backup-now/{rid}/withdraw").status_code, 303)
        self.assertIsNone(db.get_backup_request(rid)["outcome"])  # another guest's path: untouched
        task = db.record_own_backup(cluster_id=self.cid, node="n", vmid=100, pbs_host=PBS, store=STORE, ns="",
                                    grp="vm/100", started_at=datetime.now(UTC), request_id=rid)  # fmt: skip
        db.set_backup_request_task(rid, task, pbs_host=PBS, store=STORE, ns="", grp="vm/100")
        self.post(f"{BASE}/{rid}/withdraw")
        self.assertIsNone(db.get_backup_request(rid)["outcome"])  # its backup runs: never aborted here
        db.finish_own_task(task, ended_at=datetime.now(UTC), ok=False, detail="node_busy: lock")
        self.post(f"{BASE}/{rid}/withdraw")
        self.assertEqual(db.get_backup_request(rid)["outcome"], "withdrawn")
        self.assertEqual(self.audits(), ["conductor.backup_requested", "conductor.backup_request_withdrawn"])

    def test_release_asks_the_plan_to_unprotect(self) -> None:
        self.post()
        rid = self.only()["id"]
        now = datetime.now(UTC)
        self.post(f"{BASE}/{rid}/release")
        self.assertIsNone(db.get_backup_request(rid)["release_asked_at"])  # nothing to end yet
        db.end_backup_request(rid, outcome="ok", at=now)
        db.set_backup_request_snapshot(rid, pbs_host=PBS, store=STORE, ns="", grp="vm/100", snapshot_time=now,
                                       protect_until=now + timedelta(days=7))  # fmt: skip
        self.assertEqual(self.post(f"{BASE}/{rid}/release", headers=OPERATOR).status_code, 403)
        self.post(f"{BASE}/{rid}/release")
        self.assertIsNotNone(db.get_backup_request(rid)["release_asked_at"])
        self.assertEqual(self.audits()[-1], "conductor.backup_protection_released")


class Box(Case):
    def vm(self, vmid: int = 100) -> dict:
        return {"id": 7, "vmid": vmid, "name": "web-01"}

    def box(self, admin: bool = True, vmid: int = 100) -> dict:
        return backup_request.box(self.cluster, self.vm(vmid), admin, datetime.now(UTC))

    def test_what_the_box_says_through_a_requests_life(self) -> None:
        box = self.box()
        self.assertEqual((box["refused"], box["lines"], box["group"]), (None, [], "vm/100"))
        self.assertEqual(self.box(vmid=101)["refused"], "excluded")
        self.post(data={"comment": "before the update"})
        rid = self.only()["id"]
        self.state = f.state(list(self.state.guests), clusters=[f.cluster(self.cid, stopped=True)],
                             backup_requests=(f_request(rid, self.cid),))  # fmt: skip
        (line,) = self.box()["lines"]
        self.assertEqual((line["state"], line["hold"], line["can_withdraw"], line["comment"]),
                         ("waiting", "cluster_stopped", True, "before the update"))  # fmt: skip
        self.assertEqual(self.box()["refused"], "open_request")
        now = datetime.now(UTC)
        db.end_backup_request(rid, outcome="ok", at=now)
        (line,) = self.box()["lines"]
        self.assertEqual((line["state"], line["protection"]), ("done", "pending"))
        db.set_backup_request_snapshot(rid, pbs_host=PBS, store=STORE, ns="", grp="vm/100", snapshot_time=now,
                                       protect_until=now + timedelta(days=7))  # fmt: skip
        db.mark_request_protected(rid, now)
        (line,) = self.box()["lines"]
        self.assertEqual((line["protection"], line["can_release"], line["local_only"]), ("protected", True, False))
        db.release_backup_request(rid, at=now, release="expired")
        (line,) = self.box()["lines"]
        self.assertEqual((line["protection"], line["can_release"]), ("over_expired", False))

    def test_a_start_the_executor_refused_is_named_on_the_waiting_line(self) -> None:
        self.post()
        request = self.only()
        self.state = f.state(list(self.state.guests), clusters=[f.cluster(self.cid)],
                             backup_requests=(f_request(request["id"], self.cid),))  # fmt: skip
        self.assertEqual(self.box()["lines"][0]["refusal"], "")
        at = request["requested_at"] + timedelta(seconds=30)
        rows = [{"grp": "vm/100", "reason": "guest_locked", "decided_at": at},
                {"grp": "vm/101", "reason": "node_busy", "decided_at": at}]  # fmt: skip
        with mock.patch.object(db, "list_backup_decisions", return_value=rows):
            (line,) = self.box()["lines"]
        self.assertEqual((line["state"], line["hold"]), ("waiting", ""))
        self.assertIn("gesperrt", line["refusal"])
        with mock.patch.object(db, "list_backup_decisions", return_value=[*rows, {**rows[0], "reason": "requested"}]):
            self.assertEqual(self.box()["lines"][0]["refusal"], "")  # the newest decision started it

    def test_the_fragment_renders_for_admins_and_without_buttons_for_others(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'n', 100, 'web-01', 'daily')"
                        " RETURNING id",
                        (self.cid,))  # fmt: skip
            vm_id = cur.fetchone()["id"]
            conn.commit()
        self.post(data={"comment": "before <the> update"})
        url = f"/clusters/pve-a/vms/{vm_id}/backup-request"
        html = self.client.get(url, headers=ADMIN).text
        self.assertIn("before &lt;the&gt; update", html)
        self.assertIn("/withdraw", html)
        self.assertIn("disabled", html)  # an open request: no second one
        other = self.client.get(url, headers=OPERATOR).text
        self.assertIn("before &lt;the&gt; update", other)
        self.assertNotIn("<form", other)
        self.assertNotIn("<button", other)
        self.assertEqual(self.client.get("/clusters/pve-a/vms/99999/backup-request", headers=ADMIN).status_code, 404)

    def test_nothing_where_backup_sentinel_does_not_run_the_backups(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.assertIsNone(self.box())


def f_request(rid: int, cid: int):
    from app.services.conductor.model import BackupRequest

    at = f.NOW - timedelta(minutes=1)
    return BackupRequest(rid, cid, 100, "now", at, at, at + timedelta(hours=24))
