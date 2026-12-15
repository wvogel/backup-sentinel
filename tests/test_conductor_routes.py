"""Routes that edit the conductor settings (gated: database tests truncate tables)."""

import os
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from datetime import UTC, datetime, timedelta

import pytest
from fake_pbs import FakePbs
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db
from app.i18n import set_language
from app.services.api_client import APIError
from app.services.conductor import readiness
from app.web import auth
from app.web.routes_conductor import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}
VIEWER = {"x-forwarded-email": "bob@example.com"}


RET_DAILY = {"ret.0.daily.keep-daily": "14"}


def setUpModule() -> None:
    db.init_db()


def _job(job_id: str, storage: str, vmids: list[int], schedule: str = "21:00") -> dict:
    return {"kind": "backup", "job_id": job_id, "storage": storage, "schedule": schedule, "vmids": vmids}


class ConductorRoutesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, scheduled_jobs, conductor_datastore, conductor_namespace, conductor_route,"
                " conductor_pbs, conductor_takeover, conductor_tasks RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        db.create_cluster("B", "b", "https://pve-b.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("a")["id"]
        other = db.get_cluster_by_slug("b")["id"]
        with db.connect() as conn, conn.cursor() as cur:
            for cluster_id, vmid in [(self.cid, 100), (self.cid, 101), (self.cid, 102), (other, 900)]:
                cur.execute(
                    "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', %s, %s, 'daily')",
                    (cluster_id, vmid, f"vm{vmid}"),
                )
            conn.commit()
            cur.execute(
                "INSERT INTO nodes (cluster_id, name, status) VALUES (%s, 'node-a', 'online'), (%s, 'node-b', 'online')",
                (self.cid, self.cid),
            )
            conn.commit()
        db.replace_pve_storages(
            self.cid,
            [
                self.storage("local-lvm"), self.storage("local-zfs"), self.storage("ceph-vm", shared=True),
                self.storage("nfs-fleece", nodes=["node-b"]),
                self.storage("pbs-images", type="pbs", content=["images", "backup"]),
                self.storage("local", content=["iso"]), self.storage("old-nfs", disabled=True),
            ],
        )  # fmt: skip
        self.ids = {g["vmid"]: g["id"] for g in db.list_cluster_guests(self.cid)}
        self.foreign = db.list_cluster_guests(other)[0]["id"]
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
        self.audit_before = {
            e: self.audit_count(f"conductor.{e}")
            for e in ("cluster", "guests", "apply_proposal", "datastore", "route", "retention", "pbs")
        }
        self.audit_before = {f"conductor.{e}": n for e, n in self.audit_before.items()}
        patches = [
            mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
            mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations")),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        self.client = TestClient(app, follow_redirects=False)

    @staticmethod
    def storage(name: str, **fields) -> dict:
        return {
            "storage_id": name, "type": "zfspool", "content": ["images"], "nodes": [], "shared": False,
            "disabled": False, **fields,
        }  # fmt: skip

    def post(self, path: str, data: dict | None = None, headers: dict | None = None):
        return self.client.post(path, data=data or {}, headers=headers or ADMIN)

    def policies(self) -> dict:
        return db.list_guest_conductor(self.cid)

    def route_id(self) -> int:
        return db.upsert_conductor_route(
            src_host="pbs-a.example.de", src_store="store-a", src_ns="", dst_host="pbs-c.example.de",
            dst_store="store-c", dst_ns="", remote_name="r",
        )  # fmt: skip

    def audit_count(self, event: str) -> int:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM settings_audit_log WHERE key = %s", (event,))
            return cur.fetchone()["n"]

    def audited(self, event: str) -> int:
        """Entries written since setUp (the log is never truncated)."""
        return self.audit_count(event) - self.audit_before[event]

    # --- roles -------------------------------------------------------------

    def test_viewer_and_operator_get_403_everywhere(self) -> None:
        rid = self.route_id()
        for path in (
            "/clusters/a/conductor/cluster",
            "/clusters/a/conductor/guests",
            "/clusters/a/conductor/apply-proposal",
            "/conductor/datastore",
            "/conductor/retention",
            "/conductor/pbs",
            f"/conductor/route/{rid}",
        ):
            for headers in (VIEWER, OPERATOR):
                self.assertEqual(self.post(path, {"mode": "dry_run"}, headers).status_code, 403, path)
        self.assertEqual(db.get_conductor_cluster(self.cid)["mode"], "off")
        self.assertEqual(self.audited("conductor.cluster"), 0)

    def test_every_change_is_audited(self) -> None:
        rid = self.route_id()
        self.post("/clusters/a/conductor/cluster", {"mode": "dry_run"})
        self.post("/clusters/a/conductor/guests", {"vm_ids": [str(self.ids[100])], "cadence": "weekly"})
        self.post("/clusters/a/conductor/apply-proposal")
        self.post("/conductor/datastore", {"pbs_host": "pbs-a.example.de", "store": "store-a"})
        self.post(
            f"/conductor/route/{rid}",
            {"win_from_day": ["4"], "win_from_time": ["18:00"], "win_to_day": ["0"], "win_to_time": ["07:00"]},
        )
        self.post(
            "/conductor/retention",
            {"cluster": "a", "ns_host": "pbs-a.example.de", "ns_store": "store-a", "ns": ""} | RET_DAILY,
        )
        self.post("/conductor/pbs", {"pbs_host": "pbs-a.example.de", "gc_interval_days": "5"})
        for event in ("cluster", "guests", "apply_proposal", "datastore", "route", "retention", "pbs"):
            self.assertEqual(self.audited(f"conductor.{event}"), 1, event)

    # --- cluster -----------------------------------------------------------

    def test_cluster_settings_are_saved(self) -> None:
        rid = self.route_id()
        response = self.post(
            "/clusters/a/conductor/cluster",
            {
                "mode": "dry_run", "start_time": "19:15", "night_end": "06:30", "weekly_day": "5",
                "default_storage": "pbs-a", "default_route": str(rid), "default_fleecing": "local-lvm",
            },
        )  # fmt: skip
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/clusters/a#run-settings")  # the tab of the box
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual(
            (row["mode"], str(row["start_time"]), str(row["night_end"]), row["weekly_day"]),
            ("dry_run", "19:15:00", "06:30:00", 5),
        )
        self.assertEqual(
            (row["default_storage"], row["default_offsite_route"], row["default_fleecing"]), ("pbs-a", rid, "local-lvm")
        )
        # Empty again: no default.
        self.post("/clusters/a/conductor/cluster", {"default_storage": "", "default_route": "", "default_fleecing": ""})
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual(
            (row["default_storage"], row["default_offsite_route"], row["default_fleecing"]), (None, None, "")
        )

    def test_cluster_rejects_bad_values(self) -> None:
        for data in (
            {"mode": "active"},
            {"mode": "on"},
            {"default_storage": "not-a-storage"},
            {"default_route": "999"},
            {"start_time": "25:00"},
            {"night_end": "7"},
            {"weekly_day": "7"},
        ):
            self.assertEqual(self.post("/clusters/a/conductor/cluster", data).status_code, 400, data)
        self.assertEqual(db.get_conductor_cluster(self.cid)["mode"], "off")
        self.assertEqual(self.post("/clusters/zz/conductor/cluster", {"mode": "off"}).status_code, 404)

    def test_a_stale_default_target_may_stay_but_a_new_unknown_one_is_refused(self) -> None:
        db.set_conductor_cluster(self.cid, default_storage="gone")
        self.assertEqual(
            self.post("/clusters/a/conductor/cluster", {"default_storage": "gone", "mode": "off"}).status_code, 303
        )
        self.assertEqual(db.get_conductor_cluster(self.cid)["default_storage"], "gone")
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"default_storage": "other-gone"}).status_code, 400)

    def test_unicode_digits_are_refused(self) -> None:
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"start_time": "١٩:٣٠"}).status_code, 400)
        self.assertEqual(self.post("/conductor/datastore", self.datastore(gc_interval_days="١٤")).status_code, 400)

    # --- guests ------------------------------------------------------------

    def test_bulk_update_touches_exactly_the_posted_guests(self) -> None:
        response = self.post(
            "/clusters/a/conductor/guests",
            {"vm_ids": [str(self.ids[100]), str(self.ids[101])], "target": "storage:pbs-b", "cadence": "weekly"},
        )  # fmt: skip
        self.assertEqual(response.status_code, 303)
        policies = self.policies()
        self.assertEqual(set(policies), {100, 101})
        for vmid in (100, 101):
            self.assertEqual(
                (policies[vmid]["c_backup"], policies[vmid]["c_storage"], policies[vmid]["c_cadence"]),
                ("storage", "pbs-b", "weekly"),
            )

    def test_bulk_update_sets_only_what_is_posted(self) -> None:
        self.post("/clusters/a/conductor/guests", {"vm_ids": [str(self.ids[100])], "cadence": "weekly"})
        self.post("/clusters/a/conductor/guests", {"vm_ids": [str(self.ids[100])], "target": "none"})
        policy = self.policies()[100]
        self.assertEqual((policy["c_backup"], policy["c_cadence"], policy["c_offsite"]), ("none", "weekly", "default"))

    def test_bulk_update_offsite_fleecing_and_retention(self) -> None:
        rid = self.route_id()
        ids = [str(self.ids[102])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "offsite": f"route:{rid}"})
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "fleecing": "off"})
        self.post(
            "/clusters/a/conductor/guests",
            {"vm_ids": ids, "retention_change": "1", "keep-daily": "14", "keep-monthly": "0", "keep-weekly": ""},
        )
        policy = self.policies()[102]
        self.assertEqual((policy["c_offsite"], policy["c_route_id"], policy["c_fleecing"]), ("route", rid, ""))
        self.assertEqual(policy["c_retention"], {"keep-daily": 14})
        # Empty retention with the box ticked: no override; "default" fleecing: follow the node.
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "retention_change": "1", "fleecing": "default"})
        policy = self.policies()[102]
        self.assertEqual((policy["c_retention"], policy["c_fleecing"]), (None, None))
        # The offsite copy's own retention: sent by one guest's form only, never touched by anything else.
        self.assertIsNone(self.policies()[102]["c_retention_offsite"])
        self.post(
            "/clusters/a/conductor/guests",
            {"vm_ids": ids, "retention_offsite_change": "1", "offsite.keep-last": "2", "offsite.keep-daily": ""},
        )
        self.assertEqual(self.policies()[102]["c_retention_offsite"], {"keep-last": 2})
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "retention_change": "1", "keep-daily": "7"})
        policy = self.policies()[102]
        self.assertEqual((policy["c_retention"], policy["c_retention_offsite"]), ({"keep-daily": 7}, {"keep-last": 2}))
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "retention_change": "1"})
        # "no offsite copy" takes its retention along (the form does not send the hidden row either)
        self.post(
            "/clusters/a/conductor/guests",
            {"vm_ids": ids, "offsite": "none", "retention_offsite_change": "1", "offsite.keep-last": "2"},
        )
        self.assertIsNone(self.policies()[102]["c_retention_offsite"])
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "offsite": "none"})
        self.assertEqual((self.policies()[102]["c_offsite"], self.policies()[102]["c_route_id"]), ("none", None))
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "offsite": f"route:{rid}"})
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "offsite": "default"})
        self.assertEqual((self.policies()[102]["c_offsite"], self.policies()[102]["c_route_id"]), ("default", None))

    def test_bulk_update_rejects_bad_values_and_changes_nothing(self) -> None:
        one = str(self.ids[100])
        for data, expected in (
            ({"vm_ids": [one], "target": "storage:nope"}, 400),
            ({"vm_ids": [one], "target": "storage:"}, 400),
            ({"vm_ids": [one], "target": "storage"}, 400),
            ({"vm_ids": [one], "target": "sometimes"}, 400),
            ({"vm_ids": [one], "cadence": "hourly"}, 400),  # no keep-hourly in the built-in retention (D3)
            ({"vm_ids": [one], "cadence": "every_minute"}, 400),
            ({"vm_ids": [one], "offsite": "elsewhere"}, 400),
            ({"vm_ids": [one], "offsite": "route"}, 400),
            ({"vm_ids": [one], "offsite": "route:x"}, 400),
            ({"vm_ids": [one], "offsite": "route:999"}, 400),
            ({"vm_ids": [one], "retention_change": "1", "keep-daily": "1000"}, 400),
            ({"vm_ids": [one], "retention_change": "1", "keep-daily": "x"}, 400),
            ({"vm_ids": [one], "fleecing": "no spaces"}, 400),
            ({"vm_ids": [one], "fleecing": "pbs-images"}, 400),
            ({"vm_ids": [one]}, 400),
            ({"target": "none"}, 400),
            ({"vm_ids": [one, str(self.foreign)], "target": "none"}, 404),
        ):
            self.assertEqual(self.post("/clusters/a/conductor/guests", data).status_code, expected, data)
        self.assertEqual(self.policies(), {})

    # --- stage 3: the hourly cadence (D1-D3) ------------------------------------

    def test_hourly_without_keep_hourly_in_the_resolved_retention_is_refused(self) -> None:
        one = str(self.ids[100])
        response = self.post(
            "/clusters/a/conductor/guests", {"vm_ids": [one], "cadence": "hourly", "hourly_every": "2"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("keep-hourly", response.text)
        self.assertEqual(self.policies(), {})

    def test_hourly_with_keep_hourly_stores_n_and_the_nightly_flag(self) -> None:
        one = str(self.ids[100])
        db.set_conductor_cluster(self.cid, default_storage="pbs-a")
        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", {"keep-hourly": 12, "keep-daily": 30}, None)
        data = {"vm_ids": [one], "cadence": "hourly", "hourly_every": "3"}  # the nightly box not ticked
        self.assertEqual(self.post("/clusters/a/conductor/guests", data).status_code, 303)
        policy = self.policies()[100]
        self.assertEqual(
            (policy["c_cadence"], policy["c_hourly_every"], policy["c_hourly_nightly"]), ("hourly", 3, False)
        )
        self.assertEqual(policy["backup_policy_override"], "daily")  # monitoring expects it daily
        # the guest's own retention without keep-hourly: refused, nothing changes
        bad = {"vm_ids": [one], "retention_change": "1", "keep-daily": "7"}
        self.assertEqual(self.post("/clusters/a/conductor/guests", bad).status_code, 400)
        self.assertIsNone(self.policies()[100]["c_retention"])
        for n in ("0", "13"):
            data = {"vm_ids": [one], "cadence": "hourly", "hourly_every": n, "hourly_nightly": "1"}
            self.assertEqual(self.post("/clusters/a/conductor/guests", data).status_code, 400)
        data = {"vm_ids": [one], "cadence": "hourly", "hourly_every": "1", "hourly_nightly": "1"}
        self.assertEqual(self.post("/clusters/a/conductor/guests", data).status_code, 303)
        self.assertEqual((self.policies()[100]["c_hourly_every"], self.policies()[100]["c_hourly_nightly"]), (1, True))

    def test_the_hourly_window_is_validated_and_saved(self) -> None:
        bad = {"hourly_start": "19:00", "hourly_end": "07:00"}
        self.assertEqual(self.post("/clusters/a/conductor/cluster", bad).status_code, 400)
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"hourly_end": "06:00"}).status_code, 400)
        ok = {"hourly_start": "6:00", "hourly_end": ""}
        self.assertEqual(self.post("/clusters/a/conductor/cluster", ok).status_code, 303)
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual((row["hourly_start"].strftime("%H:%M"), row["hourly_end"]), ("06:00", None))

    # --- one cadence for monitoring and the conductor ---------------------------

    def override(self, vmid: int):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT p.backup_policy_override FROM vm_policies p JOIN vms v ON v.id = p.vm_id"
                " WHERE v.cluster_id = %s AND v.vmid = %s",
                (self.cid, vmid),
            )
            row = cur.fetchone()
        return row["backup_policy_override"] if row else "no row"

    def test_the_cadence_is_written_for_monitoring_too(self) -> None:
        ids = [str(self.ids[100]), str(self.ids[101])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "weekly"})
        for vmid in (100, 101):
            self.assertEqual((self.policies()[vmid]["c_cadence"], self.override(vmid)), ("weekly", "weekly"))
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "daily"})
        for vmid in (100, 101):
            self.assertEqual((self.policies()[vmid]["c_cadence"], self.override(vmid)), ("daily", "daily"))

    def test_no_backup_is_written_for_monitoring_too(self) -> None:
        self.post("/clusters/a/conductor/guests", {"vm_ids": [str(self.ids[100])], "target": "none"})
        self.assertEqual((self.policies()[100]["c_backup"], self.override(100)), ("none", "none"))
        # The cadence of a guest without a backup does not bring "never" back to daily.
        self.post("/clusters/a/conductor/guests", {"vm_ids": [str(self.ids[100])], "cadence": "weekly"})
        self.assertEqual((self.policies()[100]["c_cadence"], self.override(100)), ("weekly", "none"))

    def test_a_target_again_ends_never(self) -> None:
        ids = [str(self.ids[100])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "target": "none"})
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "target": "storage:pbs-a"})
        self.assertEqual((self.policies()[100]["c_backup"], self.override(100)), ("storage", None))
        # A cadence chosen before stays what monitoring expects when the target changes.
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "weekly"})
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "target": "default"})
        self.assertEqual(self.override(100), "weekly")

    def test_fields_that_say_nothing_about_the_cadence_leave_monitoring_alone(self) -> None:
        ids = [str(self.ids[100])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "fleecing": "off"})
        self.assertEqual(self.override(100), None)

    def test_as_the_jobs_say_stores_no_override_and_pins_no_cadence(self) -> None:
        ids = [str(self.ids[100])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "weekly"})
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "inferred", "target": "default"})
        # Automatic: no override, the conductor cadence is what the jobs say.
        self.assertEqual((self.policies()[100]["c_cadence"], self.override(100)), ("daily", None))
        # Untouched guest: saving "as the jobs say" writes no cadence at all.
        other = [str(self.ids[101])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": other, "cadence": "inferred", "offsite": "default"})
        self.assertEqual((self.policies()[101]["c_cadence"], self.override(101)), ("daily", None))

    def test_as_the_jobs_say_alone_only_clears_the_expected_kind(self) -> None:
        ids = [str(self.ids[100])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "weekly"})
        response = self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "inferred"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual((self.policies()[100]["c_cadence"], self.override(100)), ("daily", None))

    def test_the_audit_entry_names_what_monitoring_expects(self) -> None:
        self.post("/clusters/a/conductor/guests", {"vm_ids": [str(self.ids[100])], "cadence": "weekly"})
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT new_value FROM settings_audit_log WHERE key = 'conductor.guests' ORDER BY id DESC LIMIT 1"
            )
            self.assertIn("expected_kind=weekly", cur.fetchone()["new_value"])

    def conductor_state(self, vmid: int) -> tuple:
        policy = self.policies().get(vmid) or {"c_backup": "default", "c_cadence": "daily"}
        return (policy["c_backup"], policy["c_cadence"], self.override(vmid) if vmid in self.policies() else None)

    def prepare(self, state: str, vmid: int = 100) -> None:
        """auto / daily / weekly / none: the stored states a form can start from; the jobs say weekly."""
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET backup_kind = 'weekly' WHERE vmid = %s", (vmid,))
            conn.commit()
        ids = [str(self.ids[vmid])]
        if state in ("daily", "weekly"):
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": state})
        elif state == "none":
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "target": "none"})
        else:
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "offsite": "default"})  # a row, no kind

    def form(self, vmid: int = 100, **changes: str) -> dict:
        """What the guest's form posts for the stored state (nothing touched), with `changes` applied."""
        policy = self.policies()[vmid]
        override = policy["backup_policy_override"]
        data = {
            "vm_ids": str(self.ids[vmid]), "open": str(self.ids[vmid]), "retention_change": "1",
            "target": policy["c_backup"] if policy["c_backup"] != "storage" else f"storage:{policy['c_storage']}",
            "cadence": override if override in ("daily", "weekly") else "inferred",
            "offsite": "default", "fleecing": "default",
        }  # fmt: skip
        return {**data, **changes}

    def test_saving_an_untouched_form_changes_no_expected_kind_in_any_state(self) -> None:
        for state in ("auto", "daily", "weekly", "none"):
            with self.subTest(state=state):
                self.prepare(state)
                before = self.conductor_state(100)
                response = self.post("/clusters/a/conductor/guests", self.form())
                self.assertEqual(response.status_code, 303)
                self.assertEqual(self.conductor_state(100), before)
                with db.connect() as conn, conn.cursor() as cur:
                    cur.execute("DELETE FROM vm_policies")
                    conn.commit()

    def test_a_guest_without_backup_gets_one_again_with_the_expected_kind_still_detected(self) -> None:
        self.prepare("none")
        self.assertEqual(self.override(100), "none")
        self.post("/clusters/a/conductor/guests", self.form(target="storage:pbs-b"))
        policy = self.policies()[100]
        self.assertEqual((policy["c_backup"], policy["c_storage"], policy["c_cadence"]), ("storage", "pbs-b", "weekly"))
        self.assertIsNone(self.override(100))  # the jobs say weekly: monitoring keeps expecting that

    def test_explicit_weekly_back_to_automatic_clears_the_override(self) -> None:
        self.prepare("weekly")
        self.post("/clusters/a/conductor/guests", self.form(cadence="inferred"))
        self.assertEqual((self.override(100), self.policies()[100]["c_cadence"]), (None, "weekly"))  # detected weekly
        self.post("/clusters/a/conductor/guests", self.form(cadence="daily"))
        self.assertEqual((self.override(100), self.policies()[100]["c_cadence"]), ("daily", "daily"))

    def test_only_a_changed_cadence_or_no_backup_changes_the_expected_kind(self) -> None:
        ids = [str(self.ids[100]), str(self.ids[101])]
        rid = self.route_id()
        for state in ("auto", "daily", "weekly", "none"):
            for other in (
                {"fleecing": "off"},
                {"offsite": f"route:{rid}"},
                {"retention_change": "1", "keep-daily": "9"},
            ):
                with self.subTest(state=state, other=other):
                    self.prepare(state)
                    self.prepare(state, 101)
                    before = [self.conductor_state(100)[::2], self.conductor_state(101)[::2]]  # backup, override
                    self.post("/clusters/a/conductor/guests", {"vm_ids": ids, **other})  # the bar
                    inline = {k: v for k, v in self.form().items() if k in ("vm_ids", "open")}
                    self.post("/clusters/a/conductor/guests", {**self.form(), **other, **inline})  # the row
                    self.assertEqual([self.conductor_state(100)[::2], self.conductor_state(101)[::2]], before)
                    with db.connect() as conn, conn.cursor() as cur:
                        cur.execute("DELETE FROM vm_policies")
                        conn.commit()

    def test_fleecing_follows_the_offer_for_an_unknown_or_offline_node(self) -> None:
        db.replace_pve_storages(self.cid, [self.storage("local-zfs"), self.storage("nfs-fleece", nodes=["node-b"])])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET node_name = 'node-gone' WHERE vmid = 100")
            cur.execute("UPDATE nodes SET status = 'offline' WHERE name = 'node-b'")
            cur.execute("UPDATE vms SET node_name = 'node-b' WHERE vmid = 101")
            conn.commit()
        for vmid in (100, 101):  # unknown node, offline node: the cluster's storages
            response = self.post(
                "/clusters/a/conductor/guests", {"vm_ids": str(self.ids[vmid]), "fleecing": "nfs-fleece"}
            )
            self.assertEqual(response.status_code, 303, vmid)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE nodes SET status = 'online' WHERE name = 'node-b'")
            cur.execute("UPDATE vms SET node_name = 'node-a' WHERE vmid = 102")
            conn.commit()
        # A known online node: only what it can use.
        response = self.post("/clusters/a/conductor/guests", {"vm_ids": str(self.ids[102]), "fleecing": "nfs-fleece"})
        self.assertEqual(response.status_code, 400)

    # --- the guest's expanded row ------------------------------------------------

    def test_a_save_from_the_row_returns_to_that_row_with_the_notice(self) -> None:
        one = str(self.ids[100])
        response = self.post("/clusters/a/conductor/guests", {"vm_ids": one, "open": one, "cadence": "weekly"})
        self.assertEqual(response.headers["location"], f"/clusters/a?vm={one}&saved=1#overview")
        # The selection bar sends no `open`: back to the table as before.
        response = self.post("/clusters/a/conductor/guests", {"vm_ids": one, "cadence": "daily"})
        self.assertEqual(response.headers["location"], "/clusters/a#overview")

    def test_open_must_be_one_of_the_posted_guests(self) -> None:
        one, other = str(self.ids[100]), str(self.ids[101])
        for value in (other, "x", "0", "-1", "١", str(self.foreign)):
            response = self.post("/clusters/a/conductor/guests", {"vm_ids": one, "open": value, "cadence": "weekly"})
            self.assertEqual(response.status_code, 400, value)
        self.assertEqual(self.policies(), {})

    def test_the_row_form_is_admin_only_and_audited(self) -> None:
        one = str(self.ids[100])
        data = {"vm_ids": one, "open": one, "target": "none", "cadence": "inferred", "retention_change": "1"}
        for headers in (VIEWER, OPERATOR):
            self.assertEqual(self.post("/clusters/a/conductor/guests", data, headers).status_code, 403)
        self.assertEqual(self.policies(), {})
        self.assertEqual(self.audited("conductor.guests"), 0)
        self.post("/clusters/a/conductor/guests", data)
        self.assertEqual(self.audited("conductor.guests"), 1)

    # --- proposal ----------------------------------------------------------

    def test_apply_proposal_skips_conflicted_guests_and_reports_them(self) -> None:
        db.replace_scheduled_jobs(
            ("cluster", self.cid),
            [
                _job("j1", "pbs-a", [100, 101]),
                _job("j2", "pbs-b", [101], "sat 03:00"),  # 101: two storages → conflict
                _job("j3", "pbs-b", [102]),
                _job("j4", "pbs-a", [102]),  # 102: two daily storages → conflict
            ],
        )
        response = self.post("/clusters/a/conductor/apply-proposal")
        self.assertEqual(response.status_code, 303)
        location = urlsplit(response.headers["location"])
        self.assertEqual(parse_qs(location.query), {"applied": ["0"], "conflicts": ["2"], "kept": ["0"]})
        self.assertEqual(db.get_conductor_cluster(self.cid)["default_storage"], "pbs-a")
        # The conflicted guests got nothing; guest 100 already is what the new default says (nothing to write).
        self.assertTrue({101, 102}.isdisjoint(self.policies()))

    def test_apply_proposal_keeps_guests_with_settings_and_an_existing_default(self) -> None:
        db.set_conductor_cluster(self.cid, default_storage="pbs-b")
        db.upsert_guest_conductor(self.ids[100], c_backup="none")
        db.replace_scheduled_jobs(
            ("cluster", self.cid), [_job("j1", "pbs-a", [100, 101]), _job("j2", "pbs-b", [102], "sat 03:00")]
        )
        response = self.post("/clusters/a/conductor/apply-proposal")
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["kept"], ["1"])
        self.assertEqual(db.get_conductor_cluster(self.cid)["default_storage"], "pbs-b")
        policies = self.policies()
        self.assertEqual(policies[100]["c_backup"], "none")
        self.assertEqual((policies[101]["c_backup"], policies[101]["c_storage"]), ("storage", "pbs-a"))
        self.assertEqual(policies[102]["c_cadence"], "weekly")
        self.assertEqual(policies[102]["c_backup"], "default")

    def test_second_apply_writes_nothing_and_the_offer_is_gone(self) -> None:
        from app.services.conductor import page

        db.replace_scheduled_jobs(("cluster", self.cid), [_job("j1", "pbs-a", [100, 101])])
        guests = db.vm_governance_rows(self.cid)
        self.post("/clusters/a/conductor/apply-proposal")
        first = db.get_conductor_cluster(self.cid)
        self.assertEqual(first["default_storage"], "pbs-a")
        view = page.build(db.get_cluster_by_slug("a"), guests, None, True)
        self.assertEqual((view["proposal_open"], view["proposal_pending"]), (0, False))
        before = self.policies()
        response = self.post("/clusters/a/conductor/apply-proposal")
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["applied"], ["0"])
        self.assertEqual(self.policies(), before)

    def test_a_proposed_storage_that_is_no_pbs_storage_is_a_conflict_on_the_page(self) -> None:
        from app.services.conductor import page

        db.replace_scheduled_jobs(("cluster", self.cid), [_job("j1", "local-dir", [100])])
        view = page.build(db.get_cluster_by_slug("a"), db.vm_governance_rows(self.cid), None, True)
        self.assertEqual([(c["vmid"], c["storages"]) for c in view["conflicts"]], [(100, ["local-dir"])])
        self.assertEqual(view["proposal_open"], 0)

    def test_apply_fills_a_namespace_row_without_retention(self) -> None:
        from unittest import mock as m

        db.set_conductor_namespace("pbs-a.example.de", "store-a", "", None, None)
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_scheduled_jobs(
            ("pbs", pbs_id),
            [
                {
                    "kind": "prune",
                    "job_id": "p",
                    "store": "store-a",
                    "ns": "",
                    "schedule": "daily",
                    "raw": {"keep-daily": 9},
                }
            ],
        )
        with m.patch("app.services.conductor.proposal_store.db.list_scheduled_jobs", wraps=db.list_scheduled_jobs):
            self.post("/clusters/a/conductor/apply-proposal")
        row = db.get_conductor_namespace("pbs-a.example.de", "store-a", "")
        self.assertEqual(row["retention_daily"], {"keep-daily": 9})

    # --- fleecing: a choice of the cluster's storages -------------------------

    def test_the_default_fleecing_must_be_a_storage_that_holds_images(self) -> None:
        for value in ("pbs-images", "local", "old-nfs", "nowhere"):
            self.assertEqual(
                self.post("/clusters/a/conductor/cluster", {"default_fleecing": value}).status_code, 400, value
            )
        self.assertEqual(db.get_conductor_cluster(self.cid)["default_fleecing"], "")
        for value in ("local-zfs", "nfs-fleece", ""):  # "" = off
            self.assertEqual(self.post("/clusters/a/conductor/cluster", {"default_fleecing": value}).status_code, 303)
            self.assertEqual(db.get_conductor_cluster(self.cid)["default_fleecing"], value)

    def test_an_unchanged_stale_fleecing_default_is_accepted(self) -> None:
        db.set_conductor_cluster(self.cid, default_fleecing="gone")
        self.assertEqual(
            self.post("/clusters/a/conductor/cluster", {"default_fleecing": "gone", "mode": "off"}).status_code, 303
        )
        self.assertEqual(db.get_conductor_cluster(self.cid)["default_fleecing"], "gone")
        self.assertEqual(
            self.post("/clusters/a/conductor/cluster", {"default_fleecing": "other-gone"}).status_code, 400
        )

    def test_guest_fleecing_is_default_off_or_a_candidate(self) -> None:
        ids = [str(self.ids[100])]
        for value, stored in (("local-zfs", "local-zfs"), ("off", ""), ("default", None)):
            self.assertEqual(
                self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "fleecing": value}).status_code, 303
            )
            self.assertEqual(self.policies()[100]["c_fleecing"], stored)
        for value in ("pbs-images", "nowhere", "old-nfs"):
            self.assertEqual(
                self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "fleecing": value}).status_code, 400
            )

    def test_an_unchanged_stale_guest_value_is_accepted_only_where_it_is_stored(self) -> None:
        db.upsert_guest_conductor(self.ids[100], c_fleecing="gone", c_backup="storage", c_storage="gone-target")
        one, two = str(self.ids[100]), str(self.ids[101])
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": [one], "fleecing": "gone"}).status_code, 303
        )
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": [one], "target": "storage:gone-target"}).status_code,
            303,
        )
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": [one, two], "fleecing": "gone"}).status_code, 400
        )
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": [two], "target": "storage:gone-target"}).status_code,
            400,
        )

    def test_node_fleecing_is_saved_with_the_cluster_form_audited_and_admin_only(self) -> None:
        before = self.audited("conductor.cluster")
        data = {"node_fleecing.node-a": "off", "node_fleecing.node-b": "nfs-fleece"}
        for headers in (VIEWER, OPERATOR):
            self.assertEqual(self.post("/clusters/a/conductor/cluster", data, headers).status_code, 403)
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {})
        self.assertEqual(self.post("/clusters/a/conductor/cluster", data).status_code, 303)
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {"node-a": "", "node-b": "nfs-fleece"})
        self.assertEqual(self.audited("conductor.cluster"), before + 1)
        # "default" removes the override; nodes not posted stay as they are.
        self.post("/clusters/a/conductor/cluster", {"node_fleecing.node-a": "default"})
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {"node-a": None, "node-b": "nfs-fleece"})

    def test_node_fleecing_must_be_usable_on_that_node(self) -> None:
        for data in (
            {"node_fleecing.node-a": "nfs-fleece"},  # restricted to node-b
            {"node_fleecing.node-a": "pbs-images"},
            {"node_fleecing.node-a": "nowhere"},
            {"node_fleecing.node-z": "off"},  # no such node
            {"node_fleecing.": "off"},
        ):
            self.assertEqual(self.post("/clusters/a/conductor/cluster", data).status_code, 400, data)
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {})

    def test_an_unchanged_stale_node_value_is_accepted(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM nodes WHERE cluster_id = %s AND name = 'node-a'", (self.cid,))
            db.set_conductor_node(cur.fetchone()["id"], "gone")
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"node_fleecing.node-a": "gone"}).status_code, 303)
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"node_fleecing.node-a": "other"}).status_code, 400)

    # --- one select for the target and one for the offsite ---------------------

    def test_target_and_offsite_are_single_choices(self) -> None:
        rid = self.route_id()
        ids = [str(self.ids[100])]
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "target": "storage:pbs-b", "offsite": f"route:{rid}"})
        policy = self.policies()[100]
        self.assertEqual(
            (policy["c_backup"], policy["c_storage"], policy["c_offsite"], policy["c_route_id"]),
            ("storage", "pbs-b", "route", rid),
        )
        self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "target": "default", "offsite": "none"})
        policy = self.policies()[100]
        self.assertEqual((policy["c_backup"], policy["c_offsite"], policy["c_route_id"]), ("default", "none", None))

    # --- the tab a save returns to -------------------------------------------

    def test_every_redirect_names_its_tab(self) -> None:
        ids = [str(self.ids[100])]
        self.assertEqual(
            self.post("/clusters/a/conductor/cluster", {"mode": "off"}).headers["location"], "/clusters/a#run-settings"
        )
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "cadence": "daily"}).headers["location"],
            "/clusters/a#overview",
        )
        self.assertTrue(self.post("/clusters/a/conductor/apply-proposal").headers["location"].endswith("#run-settings"))
        self.assertEqual(
            self.post(
                "/conductor/datastore",
                {"pbs_host": "pbs-a.example.de", "store": "store-a", "next": "/clusters/a#overview"},
            ).headers["location"],
            "/clusters/a#overview",
        )

    # --- taking over the defaults from the jobs ------------------------------

    def test_apply_takes_over_the_default_route_fleecing_and_node_fleecing_where_none_is_set(self) -> None:
        from app.services.conductor import proposal_store
        from app.services.conductor.prefill import Proposal

        rid = self.route_id()
        route = {"src_host": "pbs-a.example.de", "src_store": "store-a", "src_ns": "", "dst_host": "pbs-c.example.de",
                 "dst_store": "store-c", "dst_ns": "", "remote_name": "r"}  # fmt: skip
        proposal = Proposal("pbs-a", {}, [route], [], 0, "local-zfs", {"node-a": "ceph-vm", "node-b": "nowhere"})
        with mock.patch.object(proposal_store, "build", return_value=proposal):
            self.post("/clusters/a/conductor/apply-proposal")
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual(
            (row["default_storage"], row["default_offsite_route"], row["default_fleecing"]), ("pbs-a", rid, "local-zfs")
        )
        # node-b's proposal is no candidate there: skipped.
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {"node-a": "ceph-vm"})

    def test_apply_leaves_what_is_set(self) -> None:
        from app.services.conductor import proposal_store
        from app.services.conductor.prefill import Proposal

        other = db.upsert_conductor_route(
            src_host="pbs-a.example.de", src_store="store-b", src_ns="", dst_host="pbs-c.example.de", dst_store="store-c",
            dst_ns="", remote_name="r",
        )  # fmt: skip
        db.set_conductor_cluster(
            self.cid, default_storage="pbs-b", default_offsite_route=other, default_fleecing="ceph-vm"
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM nodes WHERE cluster_id = %s AND name = 'node-a'", (self.cid,))
            db.set_conductor_node(cur.fetchone()["id"], "")
        route = {"src_host": "pbs-a.example.de", "src_store": "store-a", "src_ns": "", "dst_host": "pbs-c.example.de",
                 "dst_store": "store-c", "dst_ns": "", "remote_name": "r"}  # fmt: skip
        proposal = Proposal("pbs-a", {}, [route], [], 0, "local-zfs", {"node-a": "ceph-vm"})
        with mock.patch.object(proposal_store, "build", return_value=proposal):
            self.post("/clusters/a/conductor/apply-proposal")
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual(
            (row["default_storage"], row["default_offsite_route"], row["default_fleecing"]), ("pbs-b", other, "ceph-vm")
        )
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {"node-a": ""})

    # --- never over what the admin saved; routes and fleecing per cluster/node --

    def test_take_over_never_replaces_what_a_saved_form_holds(self) -> None:
        from app.services.conductor import page, proposal_store
        from app.services.conductor.prefill import Proposal

        rid = self.route_id()
        route = {"src_host": "pbs-a.example.de", "src_store": "store-a", "src_ns": "", "dst_host": "pbs-c.example.de",
                 "dst_store": "store-c", "dst_ns": "", "remote_name": "r"}  # fmt: skip
        self.post(
            "/clusters/a/conductor/cluster", {"default_storage": "pbs-a", "default_route": "", "default_fleecing": ""}
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM nodes WHERE cluster_id = %s AND name = 'node-a'", (self.cid,))
            db.set_conductor_node(cur.fetchone()["id"], None)
        proposal = Proposal("pbs-a", {}, [route], [], 0, "local-zfs", {"node-a": "ceph-vm"})
        with mock.patch.object(proposal_store, "build", return_value=proposal):
            self.post("/clusters/a/conductor/apply-proposal")
            view = page.build(db.get_cluster_by_slug("a"), db.vm_governance_rows(self.cid), None, True)
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual((row["default_offsite_route"], row["default_fleecing"]), (None, ""))
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {"node-a": None})
        self.assertFalse(view["proposal_pending"])  # nothing left to offer
        self.assertIsNotNone(rid)

    def test_a_route_of_another_cluster_is_refused_unless_it_is_in_use(self) -> None:
        foreign = db.upsert_conductor_route(
            src_host="pbs-z.example.de", src_store="store-z", src_ns="", dst_host="pbs-y.example.de", dst_store="store-y",
            dst_ns="", remote_name="r",
        )  # fmt: skip
        ids = [str(self.ids[100])]
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"default_route": str(foreign)}).status_code, 400)
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "offsite": f"route:{foreign}"}).status_code, 400
        )
        db.upsert_guest_conductor(self.ids[100], c_offsite="route", c_route_id=foreign)  # in use by the posted guest
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "offsite": f"route:{foreign}"}).status_code, 303
        )
        db.set_conductor_cluster(self.cid, default_offsite_route=foreign)
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"default_route": str(foreign)}).status_code, 303)

    def test_guest_fleecing_must_be_usable_on_the_guests_node(self) -> None:
        # nfs-fleece is restricted to node-b; the guests live on node-a
        ids = [str(self.ids[100])]
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "fleecing": "nfs-fleece"}).status_code, 400
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET node_name = 'node-b' WHERE vmid = 100")
            conn.commit()
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": ids, "fleecing": "nfs-fleece"}).status_code, 303
        )
        # several guests: every one of them must be able to use it
        both = [str(self.ids[100]), str(self.ids[101])]
        self.assertEqual(
            self.post("/clusters/a/conductor/guests", {"vm_ids": both, "fleecing": "nfs-fleece"}).status_code, 400
        )

    # --- datastores --------------------------------------------------------

    def datastore(self, **extra) -> dict:
        return {"pbs_host": "pbs-a.example.de", "store": "store-a", "mode": "dry_run", **extra}

    def test_datastore_settings_and_namespace_retention_are_saved(self) -> None:
        response = self.post(
            "/conductor/datastore",
            self.datastore(
                slow="1",
                gc_interval_days="14",
                verify_recheck_days="60",
                next="/clusters/a",
                ns=["", "ns-a"],
            )
            | {"ret.0.daily.keep-daily": "30", "ret.0.daily.keep-monthly": "6", "ret.1.weekly.keep-weekly": "5"},
        )
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/clusters/a"))
        row = db.get_conductor_datastore("pbs-a.example.de", "store-a")
        self.assertEqual(
            (row["mode"], row["slow"], row["gc_interval_days"], row["verify_recheck_days"]), ("dry_run", True, 14, 60)
        )
        root = db.get_conductor_namespace("pbs-a.example.de", "store-a", "")
        self.assertEqual(
            (root["retention_daily"], root["retention_weekly"]), ({"keep-daily": 30, "keep-monthly": 6}, None)
        )
        child = db.get_conductor_namespace("pbs-a.example.de", "store-a", "ns-a")
        self.assertEqual((child["retention_daily"], child["retention_weekly"]), (None, {"keep-weekly": 5}))
        # An unsent mode stays; a namespace without any retention gets no row.
        self.post("/conductor/datastore", self.datastore(ns=["empty"]) | {"mode": "off"})
        self.post("/conductor/datastore", {"pbs_host": "pbs-a.example.de", "store": "store-a"})
        self.assertEqual(db.get_conductor_datastore("pbs-a.example.de", "store-a")["mode"], "off")
        self.assertIsNone(db.get_conductor_namespace("pbs-a.example.de", "store-a", "empty"))
        self.post("/conductor/datastore", self.datastore())
        self.post("/conductor/datastore", {"pbs_host": "pbs-a.example.de", "store": "store-a"})
        self.assertEqual(db.get_conductor_datastore("pbs-a.example.de", "store-a")["mode"], "dry_run")
        # Unticked slow flag (the form posts its marker): not slow.
        self.post("/conductor/datastore", self.datastore(slow_field="1"))
        self.assertFalse(db.get_conductor_datastore("pbs-a.example.de", "store-a")["slow"])

    def test_the_read_threads_of_a_verify_are_saved_emptied_and_checked(self) -> None:
        key = ("pbs-a.example.de", "store-a")
        self.assertEqual(self.post("/conductor/datastore", self.datastore(verify_read_threads="4")).status_code, 303)
        self.assertEqual(db.get_conductor_datastore(*key)["verify_read_threads"], 4)
        self.post("/conductor/datastore", self.datastore())  # the field not posted (locked on an old PBS): kept
        self.assertEqual(db.get_conductor_datastore(*key)["verify_read_threads"], 4)
        self.post("/conductor/datastore", self.datastore(verify_read_threads=""))  # empty: the default again
        self.assertIsNone(db.get_conductor_datastore(*key)["verify_read_threads"])
        for bad in ("0", "33", "x"):
            self.assertEqual(
                self.post("/conductor/datastore", self.datastore(verify_read_threads=bad)).status_code, 400, bad
            )

    def test_datastore_rejects_bad_values(self) -> None:
        for data, expected in (
            (self.datastore(mode="active"), 400),
            (self.datastore(gc_interval_days="0"), 400),
            (self.datastore(gc_interval_days="31"), 400),
            (self.datastore(gc_interval_days="91"), 400),
            (self.datastore(verify_recheck_days="366"), 400),
            (self.datastore(ns=["../x"]), 400),
            (self.datastore(ns=[""]) | {"ret.0.daily.keep-daily": "1000"}, 400),
            (self.datastore(store="bad store"), 400),
            (self.datastore(pbs_host="unknown.example.de"), 404),
        ):
            self.assertEqual(self.post("/conductor/datastore", data).status_code, expected, data)
        self.assertEqual(db.list_conductor_datastores(), [])

    def test_next_must_be_a_path_on_this_server(self) -> None:
        for target, expected in (
            ("/clusters/a#run", "/clusters/a#run"),
            ("/clusters/a#run-settings", "/clusters/a#run-settings"),
            ("/clusters/a#run-readiness", "/clusters/a#run-readiness"),
            ("/clusters/a#run-jobs", "/clusters/a#run-jobs"),
            ("/clusters/a#pve-prune", "/clusters/a#pve-prune"),
            ("/clusters/a#x", "/clusters/a"),
            ("/clusters/a#overview#run", "/clusters/a"),
            ("https://evil.example/", "/"),
            ("//evil.example/", "/"),
            ("clusters/a", "/"),
            ("/\\evil.example", "/"),
            ("", "/"),
        ):
            response = self.post("/conductor/datastore", self.datastore(next=target))
            self.assertEqual(response.headers["location"], expected, target)

    # --- routes ------------------------------------------------------------

    def test_route_windows_cycle_and_rate_are_saved(self) -> None:
        rid = self.route_id()
        response = self.post(
            f"/conductor/route/{rid}",
            {
                "win_from_day": ["4", "0", ""], "win_from_time": ["18:00", "18:30", ""],
                "win_to_day": ["0", "1", ""], "win_to_time": ["07:00", "07:00", ""],
                "cycle_day": "4", "cycle_time": "18:00", "rate_in": "50MiB", "next": "/clusters/a",
            },
        )  # fmt: skip
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/clusters/a"))
        route = next(r for r in db.list_conductor_routes() if r["id"] == rid)
        self.assertEqual(
            route["windows"], [{"from": [4, "18:00"], "to": [0, "07:00"]}, {"from": [0, "18:30"], "to": [1, "07:00"]}]
        )
        self.assertEqual((route["cycle_start"], route["rate_in"]), ([4, "18:00"], "50MiB"))

    def test_route_rejects_bad_values(self) -> None:
        rid = self.route_id()
        good = {"win_from_day": ["4"], "win_from_time": ["18:00"], "win_to_day": ["0"], "win_to_time": ["07:00"]}
        for data, expected in (
            ({**good, "win_from_day": ["7"]}, 400),
            ({**good, "win_to_time": ["7am"]}, 400),
            ({**good, "rate_in": "fast"}, 400),
            ({**good, "cycle_day": "9"}, 400),
            ({**good, "cycle_time": "25:00"}, 400),
            ({"win_from_day": [""], "win_from_time": [""], "win_to_day": [""], "win_to_time": [""]}, 400),
            ({}, 400),
        ):
            self.assertEqual(self.post(f"/conductor/route/{rid}", data).status_code, expected, data)
        self.assertEqual(self.post("/conductor/route/9999", good).status_code, 404)
        self.assertIsNone(next(r for r in db.list_conductor_routes() if r["id"] == rid)["windows"])

    # --- inherited defaults: empty fields, the Run tab's retention, the PBS dialog -----------------------
    HOST = "pbs-a.example.de"

    def pull_into(self, store: str, ns: str) -> None:
        """A route from the cluster's store-a into (store, ns) of the registered PBS: a pull target."""
        db.upsert_conductor_route(
            src_host=self.HOST, src_store="store-a", src_ns="", dst_host=self.HOST, dst_store=store, dst_ns=ns,
            remote_name="r",
        )  # fmt: skip

    def test_empty_cluster_times_inherit(self) -> None:
        self.post("/clusters/a/conductor/cluster", {"start_time": "19:00", "night_end": "06:30", "weekly_day": "2"})
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual(
            (row["start_time"].strftime("%H:%M"), row["night_end"].strftime("%H:%M"), row["weekly_day"]),
            ("19:00", "06:30", 2),
        )
        # Empty = inherit: stored as NULL, not as a copy of what applies.
        self.post("/clusters/a/conductor/cluster", {"start_time": "", "night_end": "", "weekly_day": ""})
        row = db.get_conductor_cluster(self.cid)
        self.assertEqual((row["start_time"], row["night_end"], row["weekly_day"]), (None, None, None))
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"start_time": "25:00"}).status_code, 400)
        self.assertEqual(self.post("/clusters/a/conductor/cluster", {"weekly_day": "7"}).status_code, 400)

    def test_empty_datastore_numbers_inherit(self) -> None:
        self.post(
            "/conductor/datastore",
            {"pbs_host": self.HOST, "store": "store-a", "gc_interval_days": "3", "verify_recheck_days": "9"},
        )
        row = db.get_conductor_datastore(self.HOST, "store-a")
        self.assertEqual((row["gc_interval_days"], row["verify_recheck_days"]), (3, 9))
        self.post(
            "/conductor/datastore",
            {"pbs_host": self.HOST, "store": "store-a", "gc_interval_days": "", "verify_recheck_days": ""},
        )
        row = db.get_conductor_datastore(self.HOST, "store-a")
        self.assertEqual((row["gc_interval_days"], row["verify_recheck_days"]), (None, None))

    def test_the_run_tab_and_the_datastore_dialog_write_the_same_rows(self) -> None:
        self.pull_into("store-b", "copy")
        grid = {
            "cluster": "a",
            "ns_host": [self.HOST, self.HOST],
            "ns_store": ["store-a", "store-b"],
            "ns": ["", "copy"],
        }
        data = grid | {"ret.0.daily.keep-daily": "14", "ret.0.weekly.keep-weekly": "4", "ret.1.offsite.keep-last": "2"}
        response = self.post("/conductor/retention", data | {"next": "/clusters/a#run-settings"})
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/clusters/a#run-settings"))
        root = db.get_conductor_namespace(self.HOST, "store-a", "")
        self.assertEqual((root["retention_daily"], root["retention_weekly"]), ({"keep-daily": 14}, {"keep-weekly": 4}))
        # An offsite row is the retention of every copy there: both columns.
        copy = db.get_conductor_namespace(self.HOST, "store-b", "copy")
        self.assertEqual((copy["retention_daily"], copy["retention_weekly"]), ({"keep-last": 2}, {"keep-last": 2}))
        # The datastore dialog writes through the same function: its post changes the same row.
        self.post(
            "/conductor/datastore",
            {"pbs_host": self.HOST, "store": "store-a", "ns": [""], "ret.0.daily.keep-daily": "21"},
        )
        self.assertEqual(db.get_conductor_namespace(self.HOST, "store-a", "")["retention_daily"], {"keep-daily": 21})
        # A form with the datastore's own host and store, as the dialog posts them, works as well ...
        self.post(
            "/conductor/datastore",
            {"pbs_host": self.HOST, "store": "store-a", "ns_host": [self.HOST], "ns_store": ["store-a"], "ns": [""]}
            | {"ret.0.daily.keep-daily": "22"},
        )
        self.assertEqual(db.get_conductor_namespace(self.HOST, "store-a", "")["retention_daily"], {"keep-daily": 22})
        # ... one that names another datastore does not.
        bad = {"pbs_host": self.HOST, "store": "store-a", "ns_host": [self.HOST], "ns_store": ["store-b"], "ns": [""]}
        self.assertEqual(self.post("/conductor/datastore", bad | {"ret.0.daily.keep-daily": "1"}).status_code, 400)
        self.assertEqual(db.get_conductor_namespace(self.HOST, "store-a", "")["retention_daily"], {"keep-daily": 22})

    def test_the_gc_interval_is_capped_at_30_days_everywhere(self) -> None:
        # The observer reads 35 days of task history: a longer interval could never be satisfied.
        self.assertEqual(self.post("/conductor/datastore", self.datastore(gc_interval_days="30")).status_code, 303)
        self.assertEqual(
            self.post("/conductor/pbs", {"pbs_host": self.HOST, "gc_interval_days": "30"}).status_code, 303
        )
        # a PBS's line (Mbit/s): what a first pull's estimate divides its size by; empty = the built-in 600
        self.assertEqual(self.post("/conductor/pbs", {"pbs_host": self.HOST, "line_mbit": "250"}).status_code, 303)
        self.assertEqual(db.get_conductor_pbs(self.HOST)["line_mbit"], 250)
        self.assertEqual(self.post("/conductor/pbs", {"pbs_host": self.HOST, "line_mbit": "0"}).status_code, 400)
        self.assertEqual(self.post("/conductor/pbs", {"pbs_host": self.HOST, "line_mbit": ""}).status_code, 303)
        self.assertIsNone(db.get_conductor_pbs(self.HOST)["line_mbit"])
        for path, data in (
            ("/conductor/datastore", self.datastore(gc_interval_days="31")),
            ("/conductor/pbs", {"pbs_host": self.HOST, "gc_interval_days": "31"}),
        ):
            self.assertEqual(self.post(path, data).status_code, 400, path)
        self.assertEqual(db.get_conductor_datastore(self.HOST, "store-a")["gc_interval_days"], 30)

    def test_a_partial_datastore_post_keeps_slow(self) -> None:
        self.post("/conductor/datastore", self.datastore(slow="1", slow_field="1"))
        self.assertTrue(db.get_conductor_datastore(self.HOST, "store-a")["slow"])
        self.post("/conductor/datastore", {"pbs_host": self.HOST, "store": "store-a", "gc_interval_days": "5"})
        self.assertTrue(db.get_conductor_datastore(self.HOST, "store-a")["slow"])  # not posted: unchanged
        self.post("/conductor/datastore", self.datastore(slow_field="1"))  # the form with the box unticked
        self.assertFalse(db.get_conductor_datastore(self.HOST, "store-a")["slow"])

    def test_the_datastore_dialog_takes_an_offsite_row_only_for_a_pull_target(self) -> None:
        base = {"pbs_host": self.HOST, "store": "store-a", "ns": [""], "ret.0.offsite.keep-last": "2"}
        self.assertEqual(self.post("/conductor/datastore", base).status_code, 400)
        self.assertIsNone(db.get_conductor_namespace(self.HOST, "store-a", ""))
        self.pull_into("store-a", "")
        self.assertEqual(self.post("/conductor/datastore", base).status_code, 303)
        self.assertEqual(db.get_conductor_namespace(self.HOST, "store-a", "")["retention_daily"], {"keep-last": 2})

    def test_a_failed_audit_write_is_logged_and_does_not_fail_the_request(self) -> None:
        with (
            mock.patch.object(db, "append_audit_event", side_effect=RuntimeError("disk full")),
            self.assertLogs("app.web.routes_conductor", level="ERROR") as logged,
        ):
            response = self.post("/clusters/a/conductor/cluster", {"mode": "dry_run"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(len(logged.records), 1)
        self.assertIn("conductor.cluster", logged.output[0])

    def test_the_route_audit_names_the_cycle_start(self) -> None:
        rid = self.route_id()
        self.post(f"/conductor/route/{rid}", {"cycle_day": "4", "cycle_time": "18:00", "inherit_windows": "1"})
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM settings_audit_log WHERE key = 'conductor.route' ORDER BY id DESC LIMIT 1")
            entry = dict(cur.fetchone())
        self.assertIn("cycle_start=[4, '18:00']", " ".join(str(v) for v in entry.values()))

    def test_retention_route_validation(self) -> None:
        ok = {"cluster": "a", "ns_host": self.HOST, "ns_store": "store-a", "ns": "", "ret.0.daily.keep-daily": "1"}
        for data, expected in (
            (ok | {"ret.0.daily.keep-daily": "1000"}, 400),
            (ok | {"ret.0.daily.keep-daily": "x"}, 400),
            (ok | {"ns": "../x"}, 400),
            (ok | {"ns_store": "bad store"}, 400),
            (ok | {"ns_host": "unknown.example.de"}, 404),
            (
                {"cluster": "a", "ns_host": [self.HOST, self.HOST], "ns_store": "store-a", "ns": ""},
                400,
            ),  # lists of different length
            ({"cluster": "a"}, 400),  # nothing to change
            ({k: v for k, v in ok.items() if k != "cluster"}, 404),  # no cluster named
            (ok | {"cluster": "nope"}, 404),
            (ok, 303),
        ):
            self.assertEqual(self.post("/conductor/retention", data).status_code, expected, data)
        self.assertEqual(
            self.post("/conductor/retention", ok | {"next": "https://evil.example/"}).headers["location"], "/#run"
        )

    def test_retention_route_only_writes_what_the_run_tab_shows(self) -> None:
        base = {"cluster": "a", "ns_host": self.HOST, "ns_store": "store-a", "ns": ""}
        # A namespace that is neither a target nor an offsite destination of the cluster.
        self.assertEqual(
            self.post("/conductor/retention", base | {"ns": "elsewhere", "ret.0.daily.keep-daily": "1"}).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                "/conductor/retention", base | {"ns_store": "store-z", "ret.0.daily.keep-daily": "1"}
            ).status_code,
            400,
        )
        self.assertIsNone(db.get_conductor_namespace(self.HOST, "store-z", ""))
        # An offsite row only for a namespace a sync writes into.
        self.assertEqual(self.post("/conductor/retention", base | {"ret.0.offsite.keep-last": "2"}).status_code, 400)
        self.pull_into("store-b", "copy")
        copy = base | {"ns_store": "store-b", "ns": "copy"}
        self.assertEqual(self.post("/conductor/retention", copy | {"ret.0.offsite.keep-last": "2"}).status_code, 303)

    def test_a_kind_not_posted_keeps_its_stored_value_and_the_audit_names_what_was_written(self) -> None:
        db.set_conductor_namespace(self.HOST, "store-a", "", {"keep-daily": 10}, {"keep-weekly": 3})
        base = {"cluster": "a", "ns_host": self.HOST, "ns_store": "store-a", "ns": ""}
        self.post("/conductor/retention", base | {"ret.0.daily.keep-daily": "20"})  # weekly not posted
        row = db.get_conductor_namespace(self.HOST, "store-a", "")
        self.assertEqual((row["retention_daily"], row["retention_weekly"]), ({"keep-daily": 20}, {"keep-weekly": 3}))
        self.post("/conductor/retention", base | {"ret.0.daily.keep-daily": "20", "ret.0.weekly.keep-weekly": ""})
        self.assertIsNone(
            db.get_conductor_namespace(self.HOST, "store-a", "")["retention_weekly"]
        )  # posted empty clears
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT new_value FROM settings_audit_log WHERE key = 'conductor.retention' ORDER BY id DESC LIMIT 1"
            )
            detail = cur.fetchone()["new_value"]
        self.assertIn(f"{self.HOST}/store-a: daily={{'keep-daily': 20}}, weekly=-", detail)
        self.post(
            "/conductor/datastore",
            {"pbs_host": self.HOST, "store": "store-a", "ns": [""], "ret.0.daily.keep-daily": "21"},
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT new_value FROM settings_audit_log WHERE key = 'conductor.datastore' ORDER BY id DESC LIMIT 1"
            )
            self.assertIn("daily={'keep-daily': 21}", cur.fetchone()["new_value"])

    def test_a_cycle_day_without_a_time_inherits_the_time(self) -> None:
        rid = self.route_id()
        rows = {"win_from_day": ["1"], "win_from_time": ["20:00"], "win_to_day": ["2"], "win_to_time": ["06:00"]}
        self.assertEqual(self.post(f"/conductor/route/{rid}", rows | {"cycle_day": "3"}).status_code, 303)
        route = next(r for r in db.list_conductor_routes() if r["id"] == rid)
        self.assertEqual(route["cycle_start"], [3, "18:00"])  # the built-in time
        self.post(f"/conductor/route/{rid}", rows | {"cycle_time": "09:30"})
        route = next(r for r in db.list_conductor_routes() if r["id"] == rid)
        self.assertEqual(route["cycle_start"], [4, "09:30"])  # the built-in day

    def test_pbs_dialog_saves_and_empty_inherits(self) -> None:
        data = {
            "pbs_host": self.HOST,
            "pulls_per_direction": "2",
            "pulls_per_link": "1",
            "gc_interval_days": "5",
            "verify_recheck_days": "20",
            "pbs.daily.keep-daily": "40",
            "pbs.daily.keep-monthly": "3",
            "pbs.offsite.keep-last": "6",
            "next": "/clusters/a",
        }
        response = self.post("/conductor/pbs", data)
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/clusters/a"))
        row = db.get_conductor_pbs(self.HOST)
        self.assertEqual((row["pulls_per_direction"], row["gc_interval_days"], row["verify_recheck_days"]), (2, 5, 20))
        self.assertEqual(row["pulls_per_link"], 1)
        self.assertEqual(
            (row["retention_daily"], row["retention_weekly"], row["retention_offsite"]),
            ({"keep-daily": 40, "keep-monthly": 3}, None, {"keep-last": 6}),
        )
        self.assertEqual(self.audited("conductor.pbs"), 1)
        # Everything empty = inherit again.
        self.post(
            "/conductor/pbs",
            {
                "pbs_host": self.HOST,
                "pulls_per_direction": "",
                "gc_interval_days": "",
                "verify_recheck_days": "",
                "pbs.daily.keep-daily": "",
                "pbs.offsite.keep-last": "",
            },
        )
        row = db.get_conductor_pbs(self.HOST)
        self.assertEqual(
            [
                row[k]
                for k in (
                    "pulls_per_direction",
                    "gc_interval_days",
                    "verify_recheck_days",
                    "retention_daily",
                    "retention_offsite",
                )
            ],
            [None] * 5,
        )

    def test_pbs_dialog_validation(self) -> None:
        base = {"pbs_host": self.HOST, "gc_interval_days": "5"}
        for data, expected in (
            (base | {"gc_interval_days": "0"}, 400),
            (base | {"gc_interval_days": "91"}, 400),
            (base | {"verify_recheck_days": "366"}, 400),
            (base | {"pulls_per_direction": "0"}, 400),
            (base | {"pulls_per_direction": "9"}, 400),
            (base | {"pulls_per_link": "0"}, 400),
            (base | {"pulls_per_link": "9"}, 400),
            (base | {"pbs.daily.keep-daily": "1000"}, 400),
            (base | {"pbs.weekly.keep-nope": "1"}, 400),
            ({"pbs_host": self.HOST}, 400),  # nothing to change
            (base | {"pbs_host": "unknown.example.de"}, 404),
            (base, 303),
        ):
            self.assertEqual(self.post("/conductor/pbs", data).status_code, expected, data)
        self.assertEqual(self.audited("conductor.pbs"), 1)  # only the accepted one

    def test_route_windows_can_inherit(self) -> None:
        rid = self.route_id()
        rows = {"win_from_day": ["1"], "win_from_time": ["20:00"], "win_to_day": ["2"], "win_to_time": ["06:00"]}
        self.post(f"/conductor/route/{rid}", rows | {"cycle_day": "3", "cycle_time": "09:00"})
        route = next(r for r in db.list_conductor_routes() if r["id"] == rid)
        self.assertEqual(
            (route["windows"], route["cycle_start"]), ([{"from": [1, "20:00"], "to": [2, "06:00"]}], [3, "09:00"])
        )
        self.post(f"/conductor/route/{rid}", rows | {"inherit_windows": "1", "cycle_day": "", "cycle_time": ""})
        route = next(r for r in db.list_conductor_routes() if r["id"] == rid)
        self.assertEqual((route["windows"], route["cycle_start"]), (None, None))


class TakeoverRoutesTestCase(unittest.TestCase):
    """The takeover routes and the confirm box (the fake PBS answers for pbs-a.example.de). The set-up and
    the helpers are those of ConductorRoutesTestCase (borrowed, so its tests do not run twice)."""

    HOST, STORE = "pbs-a.example.de", "store-a"
    storage = staticmethod(ConductorRoutesTestCase.storage)
    post = ConductorRoutesTestCase.post
    datastore = ConductorRoutesTestCase.datastore
    audit_count = ConductorRoutesTestCase.audit_count

    def setUp(self) -> None:
        ConductorRoutesTestCase.setUp(self)
        set_language("de")
        readiness.reset()
        self.fake = FakePbs(self.HOST, authid="t")
        self.fake.add_datastore(self.STORE, **{"gc-schedule": "sat 18:15"})
        self.fake.permissions[f"/datastore/{self.STORE}"] = {"Datastore.Modify": 1, "Datastore.Verify": 1}
        self.fake.add_job(
            "prune", "daily-prune", store=self.STORE, schedule="0:30", **{"keep-daily": 30, "keep-monthly": 6}
        )
        self.fake.add_job("verify", "v-1234abcd-0001", store=self.STORE, schedule="sat 1:00")
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        self.fake.patch(patcher)
        db.set_conductor_datastore(self.HOST, self.STORE, mode="dry_run")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE conductor_datastore SET dry_run_since = %s", (datetime.now(UTC) - timedelta(days=2),))
            conn.commit()

    def form(self, **extra) -> dict:
        return {"pbs": self.HOST, "store": self.STORE, "next": "/clusters/a#overview", **extra}

    def preview(self, headers: dict | None = None):
        query = {"pbs": self.HOST, "store": self.STORE, "next": "/clusters/a#overview"}
        return self.client.get("/conductor/datastore/activate-preview", params=query, headers=headers or ADMIN)

    def audit_rows(self, event: str) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM settings_audit_log WHERE key = %s ORDER BY id DESC LIMIT 1", (event,))
            return [dict(r) for r in cur.fetchall()]

    def test_the_takeover_routes_are_admin_only(self) -> None:
        for headers in (VIEWER, OPERATOR):
            self.assertEqual(self.post("/conductor/datastore/activate", self.form(), headers).status_code, 403)
            self.assertEqual(self.post("/conductor/datastore/hand-back", self.form(), headers).status_code, 403)
            self.assertEqual(self.preview(headers).status_code, 403)
        self.assertEqual([c for c in self.fake.calls if c[0] != "GET"], [])
        self.assertEqual(db.get_conductor_datastore(self.HOST, self.STORE)["mode"], "dry_run")

    def test_the_datastore_form_cannot_set_active(self) -> None:
        self.assertEqual(self.post("/conductor/datastore", self.datastore(mode="active")).status_code, 400)
        self.assertEqual(db.get_conductor_datastore(self.HOST, self.STORE)["mode"], "dry_run")
        db.set_conductor_datastore(self.HOST, self.STORE, mode="active")
        for mode in ("dry_run", "off"):  # active is left only by the hand-back
            self.assertEqual(self.post("/conductor/datastore", self.datastore(mode=mode)).status_code, 400, mode)
        self.assertEqual(db.get_conductor_datastore(self.HOST, self.STORE)["mode"], "active")
        # The dialog of an active datastore posts no mode: its other fields save.
        response = self.post(
            "/conductor/datastore", {"pbs_host": self.HOST, "store": self.STORE, "gc_interval_days": "5"}
        )
        self.assertEqual(response.status_code, 303)
        row = db.get_conductor_datastore(self.HOST, self.STORE)
        self.assertEqual((row["mode"], row["gc_interval_days"]), ("active", 5))

    def test_activate_and_hand_back_through_the_routes(self) -> None:
        response = self.post("/conductor/datastore/activate", self.form())
        self.assertEqual(response.status_code, 303)
        location = urlsplit(response.headers["location"])
        self.assertEqual((location.path, location.fragment), ("/clusters/a", "overview"))
        self.assertEqual(parse_qs(location.query)["takeover"], ["ok"])
        self.assertEqual(db.get_conductor_datastore(self.HOST, self.STORE)["mode"], "active")
        self.assertNotIn("daily-prune", self.fake.jobs["prune"])  # remembered, then deleted (v4.25.0)
        (audit,) = self.audit_rows("conductor.activate")
        self.assertEqual(audit["actor"], "alice@example.com")
        self.assertIn("dry_run -> active", audit["new_value"])
        response = self.post("/conductor/datastore/hand-back", self.form())
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["takeover"], ["handed_back"])
        self.assertEqual(db.get_conductor_datastore(self.HOST, self.STORE)["mode"], "dry_run")
        self.assertNotIn("disable", self.fake.jobs["prune"]["daily-prune"])
        (audit,) = self.audit_rows("conductor.hand_back")
        self.assertIn("active -> dry_run", audit["new_value"])

    def test_a_refused_activation_changes_nothing_and_says_so(self) -> None:
        del self.fake.permissions[f"/datastore/{self.STORE}"]
        response = self.post("/conductor/datastore/activate", self.form())
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["takeover"], ["refused"])
        self.assertEqual([c for c in self.fake.calls if c[0] != "GET"], [])
        self.assertEqual(db.get_conductor_datastore(self.HOST, self.STORE)["mode"], "dry_run")

    def test_a_concurrent_switch_is_a_409(self) -> None:
        from app.services.conductor import takeover

        with takeover.switching(self.HOST, self.STORE):
            self.assertEqual(self.post("/conductor/datastore/activate", self.form()).status_code, 409)
            self.assertEqual(self.post("/conductor/datastore/hand-back", self.form()).status_code, 409)
        self.assertEqual(db.get_conductor_datastore(self.HOST, self.STORE)["mode"], "dry_run")

    def test_a_hand_back_that_left_a_changed_job_off_says_so(self) -> None:
        before = dict(self.fake.jobs["prune"]["daily-prune"])
        self.post("/conductor/datastore/activate", self.form())
        # The takeover deleted the job (v4.25.0); someone made it again, off and with another retention.
        self.fake.jobs["prune"]["daily-prune"] = {**before, "disable": True, "keep-daily": 99}
        response = self.post("/conductor/datastore/hand-back", self.form())
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["takeover"], ["handed_back_skipped"])

    def test_an_item_left_off_is_dismissed_by_an_admin(self) -> None:
        before = dict(self.fake.jobs["prune"]["daily-prune"])
        self.post("/conductor/datastore/activate", self.form())
        # The takeover deleted the job (v4.25.0); someone made it again, off and with another retention.
        self.fake.jobs["prune"]["daily-prune"] = {**before, "disable": True, "keep-daily": 99}
        self.post("/conductor/datastore/hand-back", self.form())
        (row,) = db.list_takeover(self.HOST, self.STORE)
        data = self.form(takeover_id=str(row["id"]))
        for headers in (VIEWER, OPERATOR):
            self.assertEqual(self.post("/conductor/datastore/takeover-dismiss", data, headers).status_code, 403)
        self.assertEqual(
            self.post("/conductor/datastore/takeover-dismiss", self.form(takeover_id="x")).status_code, 400
        )
        self.assertEqual(
            self.post("/conductor/datastore/takeover-dismiss", self.form(takeover_id="999")).status_code, 400
        )
        self.assertEqual(self.post("/conductor/datastore/takeover-dismiss", data).status_code, 303)
        self.assertEqual(db.list_takeover(self.HOST, self.STORE), [])
        self.assertIs(self.fake.jobs["prune"]["daily-prune"]["disable"], True)

    def test_pves_values_are_adopted_for_one_namespace(self) -> None:
        from app.services import proxmox

        db.replace_pve_storages(
            self.cid,
            proxmox.pve_storages([{"storage": "pbs-a", "type": "pbs", "prune-backups": "keep-daily=7,keep-last=2"}]),
        )
        data = self.form(adopt_ns="")
        for headers in (VIEWER, OPERATOR):
            self.assertEqual(self.post("/conductor/datastore/adopt-pve", data, headers).status_code, 403)
        response = self.post("/conductor/datastore/adopt-pve", data)
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["takeover"], ["pve_adopted"])
        row = db.get_conductor_namespace(self.HOST, self.STORE, "")
        keep = {"keep-last": 2, "keep-daily": 7}
        self.assertEqual((row["retention_daily"], row["retention_weekly"]), (keep, keep))
        self.assertEqual([c for c in self.fake.calls if c[0] != "GET"], [])  # nothing written anywhere but here
        self.assertEqual(self.audit_rows("conductor.adopt_pve")[0]["actor"], "alice@example.com")
        self.assertEqual(self.post("/conductor/datastore/adopt-pve", self.form(adopt_ns="other")).status_code, 400)

    def test_bad_requests(self) -> None:
        self.assertEqual(
            self.post("/conductor/datastore/activate", self.form(pbs="unknown.example.de")).status_code, 404
        )
        self.assertEqual(self.post("/conductor/datastore/activate", self.form(store="bad store")).status_code, 400)
        self.assertEqual(
            self.post("/conductor/datastore/hand-back", self.form(pbs="unknown.example.de")).status_code, 404
        )

    def test_the_confirm_box_lists_the_checklist_the_jobs_and_the_retention(self) -> None:
        response = self.preview()
        self.assertEqual(response.status_code, 200)
        html = response.text
        for text in ("Prüfliste", "Prune-Job daily-prune", "Verify-Job v-1234abcd-0001", "GC-Zeitplan", "sat 18:15",
                     "Aufbewahrung je Namespace", "DatastoreAdmin", "/datastore/store-a",
                     "übernimmt den Job"):  # fmt: skip
            self.assertIn(text, html)
        self.assertRegex(html, r'class="button-primary js-takeover-submit" data-blocked="0">')
        self.assertEqual([c for c in self.fake.calls if c[0] != "GET"], [])

    def test_the_confirm_box_asks_for_each_stricter_namespace(self) -> None:
        db.set_conductor_namespace(self.HOST, self.STORE, "", {"keep-daily": 7}, None)
        html = self.preview().text
        self.assertIn("strenger als der heutige Job", html)
        self.assertIn('name="confirm_stricter" value="store-a/"', html)
        self.assertRegex(html, r'js-takeover-submit" data-blocked="0" disabled>')  # until the box is ticked
        response = self.post("/conductor/datastore/activate", self.form())
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["takeover"], ["refused"])
        response = self.post("/conductor/datastore/activate", self.form(confirm_stricter=["store-a/"]))
        self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["takeover"], ["ok"])

    def test_the_confirm_box_of_a_missing_right_is_locked(self) -> None:
        del self.fake.permissions[f"/datastore/{self.STORE}"]
        html = self.preview().text
        self.assertIn("DatastoreAdmin auf /datastore/store-a", html)
        self.assertIn("Sicherungen und Gruppen löschen", html)
        self.assertRegex(html, r'js-takeover-submit" data-blocked="1" disabled>')

    def test_the_confirm_box_of_an_unreachable_pbs(self) -> None:
        self.fake.request = lambda *a, **k: (_ for _ in ()).throw(APIError("Connection refused"))
        html = self.preview().text
        self.assertIn("PBS erreichbar", html)
        self.assertIn("is-missing", html)
        self.assertNotIn("Wird abgeschaltet", html)  # nothing is listed that could not be read
        self.assertRegex(html, r'js-takeover-submit" data-blocked="1" disabled>')

    def test_do_not_prune_is_saved_from_the_grid(self) -> None:
        base = self.datastore(ns=[""]) | {"ret.0.no_prune_field": "1"}
        self.post("/conductor/datastore", base | {"ret.0.no_prune": "1"})
        self.assertTrue(db.get_conductor_namespace(self.HOST, self.STORE, "")["no_prune"])
        self.post("/conductor/datastore", base | {"ret.0.daily.keep-daily": "9"})
        row = db.get_conductor_namespace(self.HOST, self.STORE, "")
        self.assertEqual((row["no_prune"], row["retention_daily"]), (False, {"keep-daily": 9}))
        # A form without the box leaves it as it is.
        self.post("/conductor/datastore", base | {"ret.0.no_prune": "1"})
        self.post("/conductor/datastore", self.datastore(ns=[""]) | {"ret.0.daily.keep-daily": "8"})
        self.assertTrue(db.get_conductor_namespace(self.HOST, self.STORE, "")["no_prune"])
        self.assertEqual(self.post("/conductor/datastore", base | {"ret.0.no_prunes": "1"}).status_code, 400)


class SwitchRoutesTestCase(unittest.TestCase):
    """The operator's switches: pause, stop, continue, PBS maintenance (admin only, audited old -> new)."""

    HOST = "pbs-a.example.de"

    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_switches RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        cid = db.get_cluster_by_slug("a")["id"]
        db.upsert_pbs_connection(
            cid, {"name": "pbs-a", "api_url": f"https://{self.HOST}:8007", "api_token_id": "t", "api_token_secret": "s"}
        )
        for patch in (
            mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
            mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        self.client = TestClient(app, follow_redirects=False)
        self.before = self.audit_id()
        self.addCleanup(self.clear_switches)

    @staticmethod
    def clear_switches() -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_switches")
            conn.commit()

    def audit_id(self) -> int:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT coalesce(max(id), 0) AS n FROM settings_audit_log")
            return cur.fetchone()["n"]

    def audit(self) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT actor, key, old_value, new_value FROM settings_audit_log WHERE id > %s AND key = 'conductor.switch'"
                " ORDER BY id",
                (self.before,),
            )
            return [dict(r) for r in cur.fetchall()]

    def post(self, path: str, data: dict | None = None, headers: dict | None = None):
        return self.client.post(path, data=data or {}, headers=headers or ADMIN)

    def row(self, scope: str = "global", key: str = "") -> dict | None:
        return next((r for r in db.list_switches() if r["scope"] == scope and r["key"] == key), None)

    def test_only_admins_write(self) -> None:
        for path in (
            "/conductor/pause",
            "/conductor/stop",
            "/conductor/continue",
            "/conductor/pbs/maintenance",
            "/conductor/pbs/continue",
        ):
            for headers in (VIEWER, OPERATOR):
                response = self.post(path, {"minutes": "30", "pbs": self.HOST}, headers)
                self.assertEqual(response.status_code, 403, path)
        self.assertEqual(db.list_switches(), [])
        self.assertEqual(self.audit(), [])

    def test_pause_sets_until_audits_and_redirects(self) -> None:
        before = datetime.now(UTC)
        response = self.post("/conductor/pause", {"minutes": "30", "next": "/clusters/a#run"})
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/clusters/a#run"))
        row = self.row()
        self.assertEqual((row["state"], row["set_by"]), ("pause", "alice@example.com"))
        self.assertAlmostEqual((row["until"] - before).total_seconds(), 1800, delta=30)
        (entry,) = self.audit()
        self.assertEqual((entry["actor"], entry["new_value"].split(" -> ")[0]), ("alice@example.com", "running"))
        self.assertRegex(entry["new_value"], r"^running -> pause until \d{4}-\d\d-\d\dT\d\d:\d\d")

    def test_pause_limits_and_custom(self) -> None:
        for minutes in ("14", "1441", "", "abc", "-5"):
            self.assertEqual(self.post("/conductor/pause", {"minutes": minutes}).status_code, 400, minutes)
        self.assertIsNone(self.row())
        for minutes in ("15", "1440"):
            self.assertEqual(self.post("/conductor/pause", {"minutes": minutes}).status_code, 303)
        self.post("/conductor/pause", {"minutes": "custom", "minutes_custom": "45"})
        self.assertAlmostEqual((self.row()["until"] - datetime.now(UTC)).total_seconds(), 2700, delta=30)
        self.assertEqual(self.post("/conductor/pause", {"minutes": "custom", "minutes_custom": "5"}).status_code, 400)

    def test_stop_continue_and_the_audit_chain(self) -> None:
        self.post("/conductor/pause", {"minutes": "60"})
        self.post("/conductor/stop")
        row = self.row()
        self.assertEqual((row["state"], row["until"]), ("stop", None))
        self.post("/conductor/continue")
        self.assertIsNone(self.row())
        self.post("/conductor/continue")  # nothing set: no entry
        news = [e["new_value"] for e in self.audit()]
        self.assertEqual(len(news), 3)
        self.assertTrue(news[0].startswith("running -> pause until"))
        self.assertTrue(news[1].startswith("pause until") and news[1].endswith("-> stop"))
        self.assertEqual(news[2], "stop -> running")

    def test_an_expired_pause_reads_as_running_in_the_audit(self) -> None:
        db.set_switch("global", "", "pause", datetime.now(UTC) - timedelta(minutes=5), "x")
        self.post("/conductor/stop")
        self.assertEqual(self.audit()[0]["new_value"], "running -> stop")

    def test_an_external_next_falls_back_to_the_start_page(self) -> None:
        response = self.post("/conductor/stop", {"next": "https://evil.example.com/"})
        self.assertEqual(response.headers["location"], "/")  # an external target falls back to the start page

    def test_maintenance(self) -> None:
        for data in (
            {"pbs": "pbs-zzz.example.de"},
            {"pbs": ""},
            {"pbs": self.HOST, "minutes": "1441"},
            {"pbs": self.HOST, "minutes": "0"},
        ):
            self.assertIn(self.post("/conductor/pbs/maintenance", data).status_code, (400, 404), data)
        self.assertIsNone(self.row("pbs", self.HOST))
        response = self.post("/conductor/pbs/maintenance", {"pbs": self.HOST.upper(), "next": "/clusters/a#overview"})
        self.assertEqual(response.headers["location"], "/clusters/a#overview")
        row = self.row("pbs", self.HOST)
        self.assertEqual(row["state"], "maintenance")
        self.assertAlmostEqual((row["until"] - datetime.now(UTC)).total_seconds(), 7200, delta=30)  # default 120
        self.post("/conductor/pbs/maintenance", {"pbs": self.HOST, "minutes": "1440"})
        self.assertAlmostEqual(
            (self.row("pbs", self.HOST)["until"] - datetime.now(UTC)).total_seconds(), 86400, delta=30
        )
        self.post("/conductor/pbs/continue", {"pbs": self.HOST})
        self.assertIsNone(self.row("pbs", self.HOST))
        audit = self.audit()
        self.assertEqual(len(audit), 3)
        self.assertEqual(audit[0]["old_value"], self.HOST)
        self.assertEqual(audit[2]["new_value"].split(" -> ")[1], "running")
        self.assertEqual(self.post("/conductor/pbs/continue", {"pbs": "pbs-zzz.example.de"}).status_code, 404)

    def test_maintenance_minutes_below_15_are_refused(self) -> None:
        self.assertEqual(self.post("/conductor/pbs/maintenance", {"pbs": self.HOST, "minutes": "14"}).status_code, 400)
        self.assertIsNone(self.row("pbs", self.HOST))
        self.assertEqual(self.post("/conductor/pbs/maintenance", {"pbs": self.HOST, "minutes": "15"}).status_code, 303)

    def test_next_to_the_settings_tab_keeps_its_fragment(self) -> None:
        response = self.post("/conductor/stop", {"next": "/settings#conductor"})
        self.assertEqual(response.headers["location"], "/settings#conductor")
        response = self.post("/conductor/continue", {"next": "/settings#nonsense"})
        self.assertEqual(response.headers["location"], "/settings")

    def test_pause_never_replaces_a_live_stop(self) -> None:
        self.post("/conductor/stop")
        written = self.row()
        before = len(self.audit())
        response = self.post("/conductor/pause", {"minutes": "30"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.row()["state"], "stop")
        self.assertEqual((self.row()["set_at"], len(self.audit())), (written["set_at"], before))

    def test_pause_replaces_an_expired_stop_or_a_pause(self) -> None:
        self.post("/conductor/pause", {"minutes": "30"})
        self.assertEqual(self.post("/conductor/pause", {"minutes": "60"}).status_code, 303)

    def test_stop_again_keeps_who_and_since(self) -> None:
        self.post("/conductor/stop")
        first = self.row()
        before = len(self.audit())
        self.post("/conductor/stop", headers={"x-forwarded-email": "alice@example.com"})
        again = self.row()
        self.assertEqual((again["set_at"], again["set_by"]), (first["set_at"], first["set_by"]))
        self.assertEqual(len(self.audit()), before)  # a no-op, not audited
