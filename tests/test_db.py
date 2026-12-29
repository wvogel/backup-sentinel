"""Database tests against a real PostgreSQL.

They TRUNCATE all tables, so they only run when BSENTINEL_DB_TESTS=1 is set
(CI does this with a throwaway Postgres service). Locally:

    docker run -d --rm --name bs-test-db -p 55432:5432 \\
      -e POSTGRES_DB=t -e POSTGRES_USER=t -e POSTGRES_PASSWORD=t postgres:18
    BSENTINEL_DB_TESTS=1 BSENTINEL_DATABASE_URL=postgresql://t:t@localhost:55432/t pytest tests/test_db.py
"""

import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db, db_governance
from app.services import sync_progress, topology_store
from app.services.vzdump_log import VmBackupRun
from app.web import activity  # noqa: F401  (registers the `pbs_activity` template global the cluster page uses)

NOW = datetime.now(UTC).replace(second=0, microsecond=0)


def setUpModule() -> None:
    db.init_db()


def _vm(vmid: int, name: str) -> dict:
    return {"node_name": "pve1", "vmid": vmid, "name": name, "backup_kind": "daily", "last_backup_at": None}


def _event(vmid: int, started_at: datetime, size: int = 10_000) -> dict:
    return {"vmid": vmid, "started_at": started_at, "size_bytes": size, "status": "ok"}


class DbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            cur.execute("TRUNCATE app_settings")
            conn.commit()
        db.create_cluster("Test", "test", "https://pve.example:8006", "secret")
        self.cid = db.get_cluster_by_slug("test")["id"]
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "online"}], [_vm(100, "a"), _vm(101, "b")])

    def vm_row(self, vmid: int) -> dict | None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM vms WHERE cluster_id = %s AND vmid = %s", (self.cid, vmid))
            return cur.fetchone()


class UnreadSourceTests(DbTestCase):
    def removed(self) -> list:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT removed_at FROM backup_events ORDER BY id")
            return [row["removed_at"] for row in cur.fetchall()]

    def test_snapshots_stay_when_a_source_could_not_be_read(self) -> None:
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, NOW)])
        db.sync_backup_events_for_source(self.cid, "pbs", [], mark_removed=False)
        self.assertEqual(self.removed(), [None])
        db.sync_backup_events_for_source(self.cid, "pbs", [])
        self.assertIsNotNone(self.removed()[0])


class HardwareSyncTests(DbTestCase):
    def node(self, name: str) -> dict | None:
        return next((n for n in db.list_nodes(self.cid) if n["name"] == name), None)

    def test_a_node_keeps_its_row_and_what_was_known_of_it_while_it_is_offline(self) -> None:
        hw = {"model": "AMD EPYC 9354 32-Core Processor", "sockets": 2, "cores": 64, "threads": 128}
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "online", "hw": hw}], [])
        first = self.node("pve1")
        db.set_conductor_node(first["id"], "local-zfs")
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "offline", "hw": {}}], [])
        self.assertEqual((self.node("pve1")["id"], self.node("pve1")["status"]), (first["id"], "offline"))
        self.assertEqual(self.node("pve1")["hw"], hw)
        self.assertEqual(db.get_conductor_node_fleecing(self.cid), {"pve1": "local-zfs"})
        # what a sync read replaces what is stored, key by key
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "online", "hw": {"threads": 96}}], [])
        self.assertEqual(self.node("pve1")["hw"], hw | {"threads": 96})
        db.sync_cluster_inventory(self.cid, [{"name": "pve2", "status": "online"}], [])
        self.assertIsNone(self.node("pve1"))

    def test_a_guest_keeps_its_config_when_a_sync_could_not_read_it(self) -> None:
        read = _vm(100, "a") | {"running": True, "vcpus": 8, "hw": {"sockets": 2, "cores": 4, "affinity": "0-7"}}
        db.sync_cluster_inventory(self.cid, [], [read])
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a") | {"running": False, "vcpus": 8, "hw": None}])
        row = next(r for r in db.vm_governance_rows(self.cid) if r["vmid"] == 100)
        self.assertEqual((row["powered_on"], row["vcpus"], row["hw"]["affinity"]), (False, 8, "0-7"))


class GoneVmTests(DbTestCase):
    def test_missing_vm_is_flagged_and_cleared_when_it_returns(self) -> None:
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a")])
        self.assertIsNotNone(self.vm_row(101)["missing_since"])
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a"), _vm(101, "b")])
        self.assertIsNone(self.vm_row(101)["missing_since"])

    def test_prune_deletes_only_gone_vms_without_backups(self) -> None:
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a"), _vm(101, "b"), _vm(102, "c")])
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(101, NOW)])
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a")])  # 101 + 102 gone, 101 has a backup
        self.assertEqual(db.prune_gone_vms_without_backups(self.cid), 1)
        self.assertIsNone(self.vm_row(102))
        self.assertIsNotNone(self.vm_row(101))
        self.assertIsNotNone(self.vm_row(100))

    def test_governance_flags_gone_vms_and_hides_those_without_backups(self) -> None:
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a"), _vm(101, "b"), _vm(102, "c")])
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(101, NOW)])
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a")])
        rows = {row["vmid"]: row for row in db.vm_governance_rows(self.cid)}
        self.assertEqual(set(rows), {100, 101})
        self.assertTrue(rows[101]["vm_gone"])
        self.assertEqual(rows[101]["backup_severity"], "ok")
        self.assertFalse(rows[100]["vm_gone"])


class StorageAndDetailTests(DbTestCase):
    def test_storages_are_replaced_on_every_sync(self) -> None:
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, NOW)])
        db.update_backup_event_storages(
            self.cid, [{**_event(100, NOW), "storage": "pbs-a"}, {**_event(100, NOW), "storage": "pbs-b"}]
        )
        db.update_backup_event_storages(self.cid, [{**_event(100, NOW), "storage": "pbs-b"}])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT storages FROM backup_events")
            self.assertEqual(cur.fetchone()["storages"], ["pbs-b"])

    def test_a_sync_that_repeats_itself_writes_no_row_again(self) -> None:
        """Rows are rewritten only when their answer changed (xmin tells a rewrite)."""
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, NOW), _event(101, NOW)])
        events = [{**_event(100, NOW), "storage": "pbs-a", "location": "rz1"}, {**_event(101, NOW), "storage": "pbs-a"}]

        def state() -> list[tuple]:
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT 'e' AS t, id, xmin::text AS x FROM backup_events"
                    " UNION ALL SELECT 'v', id, xmin::text FROM vms ORDER BY 1, 2"
                )
                return [tuple(row.values()) for row in cur.fetchall()]

        def sync(evts: list[dict], ha: dict) -> None:
            db.update_backup_event_storages(self.cid, evts)
            db.update_vm_last_backup_from_events(self.cid)
            db.update_vm_ha(self.cid, ha)

        sync(events, {100: {"state": "started"}})
        before = state()
        sync(events, {100: {"state": "started"}})
        self.assertEqual(state(), before)

        # ... and what did change still arrives: one storage gone, HA dropped.
        sync(events[:1], {})
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT v.vmid, be.storages, be.locations, v.ha, v.last_backup_at FROM backup_events be"
                " JOIN vms v ON v.id = be.vm_id ORDER BY v.vmid"
            )
            rows = cur.fetchall()
        self.assertEqual((rows[0]["storages"], rows[0]["locations"], rows[0]["ha"]), (["pbs-a"], ["rz1"], None))
        self.assertEqual((rows[1]["storages"], rows[1]["locations"]), (None, None))
        self.assertEqual(rows[0]["last_backup_at"], NOW)

    def test_task_log_details_match_the_nearest_event(self) -> None:
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, NOW), _event(100, NOW - timedelta(days=1))])
        runs = [
            VmBackupRun(vmid=100, started_at=NOW + timedelta(minutes=3), duration_seconds=305, reused_pct=90),
            VmBackupRun(vmid=100, started_at=NOW - timedelta(hours=5), duration_seconds=1),  # no event nearby
            VmBackupRun(vmid=100, started_at=NOW, failed=True),  # failed runs are ignored
        ]
        self.assertEqual(db.update_backup_event_details(self.cid, runs), 1)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT started_at, duration_seconds, reused_pct FROM backup_events ORDER BY started_at")
            older, latest = cur.fetchall()
        self.assertEqual((latest["duration_seconds"], latest["reused_pct"]), (305, 90))
        self.assertIsNone(older["duration_seconds"])

    def test_failed_run_ends_its_in_progress_placeholder(self) -> None:
        # The sync saw the backup running (placeholder); the task log says it failed.
        started = NOW - timedelta(hours=1)
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, started, size=1)])
        rows = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}
        self.assertIsNotNone(rows[100]["in_progress_since"])
        db.update_backup_event_details(self.cid, [VmBackupRun(vmid=100, started_at=started, failed=True)])
        rows = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}
        self.assertIsNone(rows[100]["in_progress_since"])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT status, finished_at FROM backup_events")
            row = cur.fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIsNotNone(row["finished_at"])

    def test_processed_tasks_are_remembered(self) -> None:
        db.mark_backup_tasks_processed(self.cid, ["UPID:a", "UPID:b"])
        db.mark_backup_tasks_processed(self.cid, ["UPID:b"])
        self.assertEqual(db.processed_backup_task_upids(self.cid), {"UPID:a", "UPID:b"})

    def test_sparkline_carries_log_details(self) -> None:
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, NOW)])
        db.update_backup_event_details(
            self.cid, [VmBackupRun(vmid=100, started_at=NOW, duration_seconds=305, full_backup=True)]
        )
        vm_id = self.vm_row(100)["id"]
        days = [d for d in db.vm_backup_sparkline_data(self.cid)[vm_id] if d["status"] == "ok"]
        self.assertEqual(len(days), 1)
        self.assertEqual(days[0]["duration_seconds"], 305)
        self.assertIs(days[0]["full_backup"], True)


class TypicalDurationTests(DbTestCase):
    def test_median_of_recent_runs_needs_three_samples(self) -> None:
        days = [NOW - timedelta(days=i) for i in range(4)]
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, d) for d in days] + [_event(101, NOW)])
        runs = [VmBackupRun(vmid=100, started_at=d, duration_seconds=s) for d, s in zip(days, (300, 310, 900, 290))]
        runs.append(VmBackupRun(vmid=101, started_at=NOW, duration_seconds=60))
        db.update_backup_event_details(self.cid, runs)
        self.assertEqual(db.typical_backup_durations(self.cid), {100: 305})


class RestoreClassTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, NOW), _event(101, NOW)])
        self.vm100 = self.vm_row(100)["id"]
        with db.connect() as conn, conn.cursor() as cur:  # guests from before v4.82.0: no settings of their own
            cur.execute("DELETE FROM vm_policies")
            conn.commit()

    def rows(self) -> dict:
        return {row["vmid"]: row for row in db.vm_governance_rows(self.cid)}

    def _set_cadence(self, cadence: str) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vm_policies (vm_id, owner_name, criticality, rpo_hours, restore_cadence) "
                "VALUES (%s, 'x', 'medium', 24, %s) "
                "ON CONFLICT (vm_id) DO UPDATE SET restore_cadence = EXCLUDED.restore_cadence",
                (self.vm100, cadence),
            )
            conn.commit()

    def test_never_tested_is_open_with_default_half_year(self) -> None:
        row = self.rows()[100]
        self.assertEqual(row["restore_due_status"], "open")
        self.assertEqual(row["restore_interval_days"], 182)  # half_year cadence default

    def test_cadence_drives_interval_and_expiry(self) -> None:
        # One field governs both: the Turnus (cadence) is the due interval.
        self._set_cadence("month")  # 30 days
        db.create_restore_test(self.vm100, (NOW - timedelta(days=100)).date(), "passed", "full", 5)
        row = self.rows()[100]
        self.assertEqual(row["restore_interval_days"], 30)
        self.assertEqual(row["restore_due_status"], "critical")
        # A longer Turnus makes the same 100-day-old test fine again.
        self._set_cadence("year")  # 365 days
        self.assertEqual(self.rows()[100]["restore_due_status"], "ok")

    def test_none_class_needs_no_test_and_survives_backup_policy_changes(self) -> None:
        db.update_vm_restore_class(self.vm100, "none")
        db.update_vm_backup_policy(self.vm100, "weekly")
        row = self.rows()[100]
        self.assertEqual(row["restore_class"], "none")
        self.assertEqual(row["restore_due_status"], "ok")

    def _set_auto(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vm_policies SET auto_restore_enabled = TRUE WHERE vm_id = %s", (self.vm100,))
            conn.commit()

    def test_weekly_backup_keeps_the_cadence(self) -> None:
        # The cadence is the due interval for every guest: no longer one for a guest backed up weekly.
        self._set_cadence("month")
        db.update_vm_backup_policy(self.vm100, "weekly")
        db.create_restore_test(self.vm100, (NOW - timedelta(days=40)).date(), "passed", "full", 5)
        row = self.rows()[100]
        self.assertEqual((row["restore_interval_days"], row["restore_due_status"]), (30, "critical"))

    def test_automatically_tested_guest_is_due_by_its_cadence(self) -> None:
        # What the restore queue tests is never "needs no test": neither by the old class nor by backup policy "none".
        self._set_cadence("month")
        db.create_restore_test(self.vm100, (NOW - timedelta(days=40)).date(), "passed", "full", 5)
        for prepare in (
            lambda: db.update_vm_restore_class(self.vm100, "none"),
            lambda: (db.update_vm_restore_class(self.vm100, "medium"), db.update_vm_backup_policy(self.vm100, "none")),
        ):
            prepare()
            self.assertEqual(self.rows()[100]["restore_due_status"], "ok")
            self._set_auto()
            self.assertEqual(self.rows()[100]["restore_due_status"], "critical")
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE vm_policies SET auto_restore_enabled = FALSE WHERE vm_id = %s", (self.vm100,))
                conn.commit()


class ThemeSettingsTests(DbTestCase):
    def test_no_settings_means_no_theme_css(self) -> None:
        from app.web.common import theme_css

        self.assertEqual(theme_css(), "")

    def test_the_own_theme_renders_css_and_neutral_does_not(self) -> None:
        from app.web.common import theme_css

        db.save_settings({"theme_name": "own", "theme_light": json.dumps({"header": "#000000"})})
        self.assertIn("--header-bg:#000000", theme_css())
        db.save_settings({"theme_name": "neutral"})
        self.assertEqual(theme_css(), "")

    def test_old_base_colours_are_read_as_the_own_theme(self) -> None:
        from app.services.theme_store import active, active_theme
        from app.web.common import theme_css

        db.save_settings({"theme_preset": "neutral", "theme_primary": "#000000", "theme_custom_css": "a{}"})
        self.assertEqual(active()[0], "own")
        self.assertIn("--header-bg:#000000", theme_css())
        self.assertNotIn("a{}", theme_css())
        self.assertEqual(active_theme()[1].primary, "#000000")

    def test_old_settings_without_a_colour_stay_neutral(self) -> None:
        from app.services.theme_store import active, active_theme

        db.save_settings({"theme_preset": "x", "theme_primary": ""})
        self.assertEqual(active()[0], "neutral")
        self.assertEqual(active_theme()[1].accent, "#2563eb")

    def test_broken_stored_colours_fall_back_to_neutral_ones(self) -> None:
        from app.services import theme
        from app.services.theme_store import active

        db.save_settings({"theme_name": "own", "theme_light": "{not json", "theme_dark": json.dumps({"bg": "red"})})
        self.assertEqual(active(), ("own", theme.NEUTRAL))


class AppearanceSettingsTests(DbTestCase):
    def save(self, **fields):
        from app.web.routes_settings import save_appearance

        return save_appearance({"theme": "own", **fields}, actor="tester")

    def sets(self):
        from app.services.theme_store import active

        return active()[1]

    def test_valid_colours_are_normalised_and_audited_per_field(self) -> None:
        self.assertEqual(self.save(light_ink=" #000 ", dark_bg="#0B0F1A"), [])
        self.assertEqual(self.sets()["light"]["ink"], "#000000")
        self.assertEqual(self.sets()["dark"]["bg"], "#0b0f1a")
        keys = {entry["key"] for entry in db.list_settings_audit_entries(10)}
        self.assertLessEqual({"theme_name", "theme_light.ink", "theme_dark.bg"}, keys)

    def test_invalid_hex_saves_nothing(self) -> None:
        self.assertEqual(self.save(light_ink="#000000", dark_accent="red"), ["dark_accent"])
        self.assertEqual(db.get_settings_dict("theme_"), {})

    def test_a_colour_that_is_not_sent_keeps_its_value(self) -> None:
        from app.web.routes_settings import save_appearance

        self.save(light_ink="#000000")
        self.assertEqual(save_appearance({"theme": "neutral"}, actor="tester"), [])
        self.assertEqual(self.sets()["light"]["ink"], "#000000")
        self.assertEqual(db.get_settings_dict("theme_")["theme_name"], "neutral")

    def test_saving_takes_over_the_old_base_colours_and_drops_them(self) -> None:
        db.save_settings({"theme_preset": "neutral", "theme_primary": "#000000", "theme_custom_css": "a{}"})
        self.assertEqual(self.save(light_accent="#ef7b2d"), [])
        stored = db.get_settings_dict("theme_")
        self.assertEqual(set(stored), {"theme_name", "theme_light", "theme_dark"})
        self.assertEqual(self.sets()["light"]["header"], "#000000")
        self.assertEqual(self.sets()["light"]["accent"], "#ef7b2d")

    def test_unknown_theme_is_an_error(self) -> None:
        from app.web.routes_settings import save_appearance

        self.assertEqual(save_appearance({"theme": "hacker"}, actor="tester"), ["theme"])


class AppearanceHttpTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_settings

        app = FastAPI()
        app.include_router(routes_settings.router)
        self.client = TestClient(app, follow_redirects=False)

    def post(self, **fields):
        return self.client.post("/settings/appearance", data={"theme": "own", **fields})

    def test_invalid_colour_redirects_with_field_error(self) -> None:
        response = self.post(light_ink="red")
        self.assertEqual(response.status_code, 303)
        self.assertIn("appearance_error=light_ink", response.headers["location"])
        page = self.client.get(response.headers["location"]).text
        self.assertIn("kein gültiger Farbwert", page)

    def test_a_pale_text_is_saved_and_warned_about(self) -> None:
        response = self.post(light_ink="#eeeeee")
        self.assertIn("appearance=saved", response.headers["location"])
        page = self.client.get(response.headers["location"]).text
        self.assertIn('class="warn-text"', page)

    def test_forged_error_names_are_ignored(self) -> None:
        page = self.client.get("/settings?appearance_error=pwned,light_<b>").text
        self.assertNotIn('class="critical-text"', page)

    def test_the_editor_offers_both_themes_and_no_custom_css(self) -> None:
        page = self.client.get("/settings").text
        self.assertIn('name="theme" value="own"', page)
        self.assertIn('name="dark_header_active"', page)
        self.assertNotIn("custom_css", page)
        self.assertNotIn('maxlength="7"', page)


class DatastoreUsageDbTests(DbTestCase):
    def test_usage_is_replaced_per_pbs_and_listed_per_cluster(self) -> None:
        db.upsert_pbs_connection(
            self.cid, {"name": "pbs1", "api_url": "https://pbs1:8007", "api_token_id": "t", "api_token_secret": "s"}
        )
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        row = {"store": "nas-b1", "total_bytes": 100, "used_bytes": 62, "avail_bytes": 38, "estimated_full_at": None}
        db.replace_datastore_usage(pbs_id, [row, {**row, "store": "old"}])
        db.replace_datastore_usage(pbs_id, [{**row, "used_bytes": 70}])
        usage = db.list_datastore_usage(self.cid)
        self.assertEqual([(u["pbs_name"], u["store"], u["used_bytes"]) for u in usage], [("pbs1", "nas-b1", 70)])

    def test_past_full_estimate_is_not_listed(self) -> None:
        db.upsert_pbs_connection(
            self.cid, {"name": "pbs1", "api_url": "https://pbs1:8007", "api_token_id": "t", "api_token_secret": "s"}
        )
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        now = datetime.now(UTC)
        row = {"store": "past", "total_bytes": 100, "used_bytes": 75, "avail_bytes": 25, "estimated_full_at": None}
        db.replace_datastore_usage(
            pbs_id,
            [
                {**row, "estimated_full_at": now - timedelta(days=180)},
                {**row, "store": "soon", "estimated_full_at": now + timedelta(days=30)},
            ],
        )
        full = {u["store"]: u["estimated_full_at"] for u in db.list_datastore_usage(self.cid)}
        self.assertIsNone(full["past"])
        self.assertIsNotNone(full["soon"])


PBS_HAMBURG = {"name": "pbs-hamburg", "api_url": "https://pbs:8007", "api_token_id": "t", "api_token_secret": "s"}


class PbsNamespaceTests(DbTestCase):
    PBS = PBS_HAMBURG

    def namespace(self) -> str:
        return db.list_pbs_connections(self.cid)[0]["namespace"]

    def test_bootstrap_rerun_without_namespace_keeps_it(self) -> None:
        db.upsert_pbs_connection(self.cid, self.PBS)
        self.assertEqual(self.namespace(), "")
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        self.assertTrue(db.update_pbs_settings(self.cid, pbs_id, " /kiel//north/ ", ""))
        self.assertEqual(self.namespace(), "kiel/north")
        db.upsert_pbs_connection(self.cid, self.PBS)
        self.assertEqual(self.namespace(), "kiel/north")
        db.upsert_pbs_connection(self.cid, {**self.PBS, "namespace": ""})
        self.assertEqual(self.namespace(), "")

    def test_aliases_are_normalized(self) -> None:
        db.upsert_pbs_connection(self.cid, self.PBS)
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        self.assertTrue(db.update_pbs_settings(self.cid, pbs_id, "kiel", "PBS-dresden, 10.20.0.2\npbs-dresden"))
        row = db.list_pbs_connections(self.cid)[0]
        self.assertEqual((row["namespace"], row["aliases"]), ("kiel", ["pbs-dresden", "10.20.0.2"]))

    def test_namespace_of_other_cluster_is_not_changed(self) -> None:
        db.upsert_pbs_connection(self.cid, {**self.PBS, "namespace": "kiel"})
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        self.assertFalse(db.update_pbs_settings(self.cid + 1, pbs_id, "x", ""))
        self.assertEqual(self.namespace(), "kiel")


class TopologyDbTests(DbTestCase):
    def test_sync_jobs_and_targets_are_replaced(self) -> None:
        db.upsert_pbs_connection(self.cid, PBS_HAMBURG)
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        job = {
            "job_id": "s-kiel",
            "direction": "pull",
            "store": "nas",
            "ns": "kiel",
            "remote_name": "kiel",
            "remote_host": "pbs-kiel",
            "remote_fingerprint": "AA",
            "remote_store": "nas-kiel",
            "remote_ns": "",
            "schedule": "daily",
            "last_run_state": "OK",
            "last_run_at": datetime.now(UTC),
            "next_run_at": None,
        }
        db.replace_pbs_sync_jobs(pbs_id, [job, {**job, "job_id": "old"}])
        db.replace_pbs_sync_jobs(pbs_id, [job])
        self.assertEqual([j["job_id"] for j in db.list_pbs_sync_jobs()], ["s-kiel"])

        target = {"storage_id": "pbs", "server": "10.0.0.5", "fingerprint": "AA", "datastore": "nas", "namespace": ""}
        db.replace_pve_pbs_targets(self.cid, [target, {**target, "storage_id": "old"}])
        db.replace_pve_pbs_targets(self.cid, [target])
        self.assertEqual([t["storage_id"] for t in db.list_pve_pbs_targets(self.cid)], ["pbs"])

    def test_direct_backup_storages_per_guest(self) -> None:
        vms = [
            {**_vm(100, "a"), "backup_storages": ["pbs-main", "pbs-side"]},
            {**_vm(101, "b"), "backup_storages": ["pbs-main"]},
        ]
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "online"}], vms)
        storages = db.job_storages_by_vmid(self.cid)
        self.assertEqual(storages, {100: ["pbs-main", "pbs-side"], 101: ["pbs-main"]})
        self.assertEqual(topology_store.guests_by_storage(storages), {"pbs-main": {100, 101}, "pbs-side": {100}})

    def test_present_guests_by_store(self) -> None:
        started = (datetime.now(UTC) - timedelta(hours=2)).replace(second=0, microsecond=0)
        events = [
            {**_event(100, started), "storage": "pbs-hamburg/nas", "location": "pbs:pbs-hamburg/nas"},
            {**_event(100, started), "storage": "pbs-berlin/nas-off", "location": "pbs:pbs-berlin/nas-off/hamburg"},
            {**_event(101, started), "storage": "pbs-hamburg/nas", "location": "pbs:pbs-hamburg/nas"},
        ]
        db.sync_backup_events_for_source(self.cid, "pbs", events)
        db.update_backup_event_storages(self.cid, events)
        self.assertEqual(
            db.present_guests_by_store(self.cid),
            {("pbs-hamburg", "nas"): {100: started, 101: started}, ("pbs-berlin", "nas-off"): {100: started}},
        )

    def test_guest_type_is_stored(self) -> None:
        vm = {
            "node_name": "n1",
            "vmid": 300,
            "name": "ct",
            "guest_type": "lxc",
            "backup_kind": "daily",
            "last_backup_at": None,
        }
        db.sync_cluster_inventory(self.cid, [{"name": "n1", "status": "online"}], [vm])
        rows = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}
        self.assertEqual(rows[300]["guest_type"], "lxc")


class CopiesAndVerifyTests(DbTestCase):
    def sync(self, events):
        pbs = [e for e in events if e.get("source", "pbs") == "pbs"]
        db.sync_backup_events_for_source(self.cid, "pbs", pbs)
        db.update_backup_event_storages(self.cid, events)

    def row(self, vmid=100):
        return {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[vmid]

    def test_copies_count_distinct_servers_of_the_last_week(self) -> None:
        main = {"storage": "pbs-main", "location": "pbs:aa/nas-b1"}
        alias = {"storage": "pbs-main/nas-b1", "location": "pbs:aa/nas-b1/ns"}
        offsite = {"storage": "pbs-offsite", "location": "pbs:bb/backup"}
        db.sync_cluster_inventory(
            self.cid, [{"name": "pve1", "status": "online"}], [_vm(100, "a"), _vm(101, "b"), _vm(102, "c")]
        )
        self.sync(
            [
                {**_event(100, NOW), **main},
                {**_event(100, NOW), **alias},
                {**_event(100, NOW - timedelta(days=1)), **offsite},
                {**_event(101, NOW), **main},
                {**_event(101, NOW - timedelta(days=20)), **offsite},  # too old
                {**_event(102, NOW), **main},
            ]
        )
        self.assertEqual(self.row(100)["copy_count"], 2)
        # The 20-day-old offsite copy still exists: ×2, but its sync stopped.
        self.assertEqual(self.row(101)["copy_count"], 2)
        self.assertEqual(self.row(101)["copy_current"], 1)
        self.assertEqual(self.row(101)["copy_status"], "warning")
        self.assertEqual(self.row(102)["copy_count"], 1)
        self.assertEqual(self.row(102)["copy_status"], "single")
        single_copy_verified = {**self.row(102), "verify_status": "ok"}
        self.assertFalse(db_governance.is_problem(single_copy_verified))

    def test_verify_status(self) -> None:
        self.sync(
            [
                {**_event(100, NOW), "verify_state": "failed", "location": "pbs:aa/x"},
                {**_event(101, NOW - timedelta(days=40)), "verify_state": "ok", "location": "pbs:aa/x"},
            ]
        )
        self.assertEqual(self.row(100)["verify_status"], "critical")
        self.assertEqual(self.row(101)["verify_status"], "warning")

    def test_recently_verified_is_ok(self) -> None:
        self.sync([{**_event(100, NOW - timedelta(days=2)), "verify_state": "ok", "location": "pbs:aa/x"}])
        row = self.row(100)
        self.assertEqual(row["verify_status"], "ok")
        self.assertIsNotNone(row["last_verified_at"])


class ProblemFlagTests(DbTestCase):
    def test_problem_flag(self) -> None:
        healthy = {"location": "pbs:aa/x", "storage": "a", "verify_state": "ok"}
        db.sync_backup_events_for_source(
            self.cid,
            "pbs",
            [
                {**_event(100, NOW), **healthy},
                {**_event(100, NOW), "location": "pbs:bb/y", "storage": "b"},
                {**_event(101, NOW), **healthy, "verify_state": "failed"},
            ],
        )
        db.update_backup_event_storages(
            self.cid,
            [
                {**_event(100, NOW), **healthy},
                {**_event(100, NOW), "location": "pbs:bb/y", "storage": "b"},
                {**_event(101, NOW), **healthy},
                {**_event(101, NOW), "location": "pbs:bb/y", "storage": "b"},
            ],
        )
        rows = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}
        self.assertFalse(rows[100]["is_problem"])  # restore "open" alone is not a problem
        self.assertTrue(rows[101]["is_problem"])  # failed verify


class VmHistoryTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        db.sync_backup_events_for_source(
            self.cid,
            "pbs",
            [_event(100, NOW - timedelta(days=d), size=1000 + d) for d in range(3)]
            + [_event(100, NOW - timedelta(days=40))],
        )
        db.update_backup_event_details(
            self.cid, [VmBackupRun(vmid=100, started_at=NOW, duration_seconds=300, reused_pct=90, full_backup=False)]
        )
        self.vm_id = self.vm_row(100)["id"]

    def test_history_lists_the_last_30_days_oldest_first(self) -> None:
        history = db.vm_backup_history(self.vm_id, days=30)
        self.assertEqual([h["size_bytes"] for h in history], [1002, 1001, 1000])
        self.assertEqual((history[-1]["duration_seconds"], history[-1]["reused_pct"]), (300, 90))

    def test_history_has_one_entry_per_backup_day_for_hourly_backups(self) -> None:
        start = NOW - timedelta(days=10)
        db.sync_backup_events_for_source(
            self.cid, "pbs", [_event(101, start + timedelta(hours=h), size=2000 + h) for h in range(72)]
        )
        history = db.vm_backup_history(self.vm_row(101)["id"], days=30)
        self.assertLessEqual(len(history), 4)  # 72 hourly backups span 3–4 backup days
        self.assertEqual(sum(h["backups"] for h in history), 72)
        self.assertEqual(history[-1]["size_bytes"], 2071)  # latest backup of the last day

    def test_api_returns_history_only_for_vms_of_that_cluster(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_clusters

        app = FastAPI()
        app.include_router(routes_clusters.router)
        client = TestClient(app)
        # The route's clock is the one the events were made with: a run that crosses the backup day's
        # change (noon) between this file's import and this request saw "today" one day later.
        clock = mock.Mock(wraps=datetime, now=mock.Mock(return_value=NOW))
        with mock.patch.object(routes_clusters, "datetime", clock):
            ok = client.get(f"/api/clusters/test/vms/{self.vm_id}/history")
        self.assertEqual(ok.status_code, 200)
        events = ok.json()["events"]
        # A bar is a day: 30 entries, the days without a backup empty, today's last.
        self.assertEqual(len(events), 30)
        self.assertEqual([e["size_bytes"] for e in events if e["status"] != "none"], [1002, 1001, 1000])
        self.assertEqual(events[-1]["size_bytes"], 1000)
        empty = next(e for e in events if e["status"] == "none")
        self.assertEqual((empty["backups"], empty["size_bytes"], empty["full_backup"]), (0, None, None))
        self.assertEqual(client.get("/api/clusters/test/vms/999999/history").status_code, 404)

    def test_probe_timeout_is_saved_and_shown_again(self) -> None:
        # The page must read the saved timeout back: the autosave form posts every
        # field, so an empty timeout field would reset it on the next change.
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_restore

        app = FastAPI()
        app.include_router(routes_restore.router)
        client = TestClient(app)
        resp = client.post(
            f"/restore/vm/{self.vm_id}/policy",
            data={"probe_timeout_minutes": "12", "restore_cadence": "half_year", "ajax": "1"},
        )
        self.assertLess(resp.status_code, 400)
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]  # what the page renders
        self.assertEqual(row["probe_window_seconds"], 720)

        from app.web import routes_clusters

        app.include_router(routes_clusters.router)
        page = client.get("/clusters/test").text
        self.assertIn('value="12"', page)  # the field shows the saved timeout
        self.assertIn("Angepasster Timeout: 12 Min.", page)  # marker in the list

    def test_vm_details_list_its_restore_tests(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_clusters

        app = FastAPI()
        app.include_router(routes_clusters.router)
        client = TestClient(app)
        url = f"/clusters/test/vms/{self.vm_id}/restore-tests"
        self.assertIn("noch keine Restore-Tests", client.get(url).text)

        cancelled = db.create_run(self.vm_id, trigger="manual")
        db.update_run(
            cancelled, status="cancelled", result="cancelled", started_at=NOW - timedelta(days=2), duration_seconds=330
        )
        db.create_run(self.vm_id)  # still queued: not a test yet
        db.create_restore_test(self.vm_id, (NOW - timedelta(days=5)).date(), "passed", "full", 20, "by hand")
        history = db.vm_restore_history(self.vm_id)
        self.assertEqual([(e["kind"], e.get("status")) for e in history], [("run", "cancelled"), ("manual", None)])

        html = client.get(url).text
        self.assertIn("abgebrochen", html)
        self.assertIn("0:05", html)
        self.assertIn("erfolgreich", html)
        self.assertNotIn("screen.png", html)  # no picture kept: no link
        from app import db_restore

        db_restore.save_screen(cancelled, b"\x89PNG", 12)
        self.assertIn(f'href="/restore/runs/{cancelled}/screen.png"', client.get(url).text)
        self.assertEqual(client.get("/clusters/test/vms/999999/restore-tests").status_code, 404)


class WeeklyStatsTests(DbTestCase):
    def test_counts_failures_and_lists_full_runs_of_the_last_week(self) -> None:
        db.sync_backup_events_for_source(
            self.cid,
            "pbs",
            [
                _event(100, NOW),
                _event(101, NOW),
                {**_event(100, NOW - timedelta(days=1)), "status": "failed", "size_bytes": 0},
                {**_event(101, NOW - timedelta(days=10)), "status": "failed", "size_bytes": 0},
            ],
        )
        db.update_backup_event_details(self.cid, [VmBackupRun(vmid=101, started_at=NOW, full_backup=True)])
        stats = db.weekly_backup_stats(NOW - timedelta(days=7))
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["full_runs"], ["Test / b"])


if __name__ == "__main__":
    unittest.main()


class ClusterPageTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_clusters

        app = FastAPI()
        app.include_router(routes_clusters.router)
        self.client = TestClient(app, follow_redirects=False)

    def page(self) -> str:
        with mock.patch("app.web.routes_clusters.running_backup_progress_peek", return_value=(None, False)):
            response = self.client.get("/clusters/test")
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_without_diagram_the_sync_dots_stay_in_the_header(self) -> None:
        db.upsert_pbs_connection(self.cid, PBS_HAMBURG)
        html = self.page()
        self.assertIn('class="sync-dots"', html)
        self.assertNotIn("data-topology", html)

    def test_running_sync_is_followed_by_sync_js(self) -> None:
        # sync.js polls a sync already running on page load (data-sync-watch);
        # the page carries no poll loop of its own.
        html = self.page()
        self.assertRegex(html, r'class="inline-form js-sync-form"\s+data-cluster-slug="test" data-sync-watch>')
        self.assertNotIn("sync-status", html)
        # Where status messages show (small cards in the corner) is part of every page.
        self.assertIn('id="toasts"', html)
        self.assertNotIn("success-lightbox", html)

    def test_invalid_restore_test_date_is_translated(self) -> None:
        form = {"vm_id": "1", "tested_at": "kein Datum", "result": "success", "recovery_type": "full"}
        response = self.client.post("/clusters/test/restore-tests", data={**form, "duration_minutes": "5"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Ungültiges Datum")

    def test_logs_open_in_a_dialog_with_copy_and_close(self) -> None:
        html = self.page()
        self.assertIn('<dialog class="log-dialog" id="sync-log-panel"', html)
        self.assertIn('id="sync-log-copy"', html)
        self.assertIn('id="sync-log-close"', html)
        self.assertNotIn('<section class="table-card hidden js-sync-log-panel"', html)

    def test_diagram_carries_the_sync_dots(self) -> None:
        db.upsert_pbs_connection(self.cid, PBS_HAMBURG)
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_datastore_usage(
            pbs_id,
            [{"store": "nas", "total_bytes": 100, "used_bytes": 40, "avail_bytes": 60, "estimated_full_at": None}],
        )
        target = {"storage_id": "pbs", "server": "pbs-hamburg", "fingerprint": "", "datastore": "nas", "namespace": ""}
        db.replace_pve_pbs_targets(self.cid, [target])
        topology_store.refresh_all()
        html = self.page()
        self.assertIn("data-topology", html)
        self.assertNotIn('class="sync-dots"', html)
        # PVE + pbs-hamburg, as coloured symbols: PVE never synced, the PBS not yet either.
        self.assertNotIn('class="sync-dot ', html)
        self.assertEqual(html.count('class="sync-icon-btn '), 2)
        self.assertIn('class="sync-icon-btn sync-fresh-critical"', html)
        self.assertIn('class="sync-icon-btn sync-fresh-unknown"', html)

    def running_sync(self) -> tuple[int, str]:
        """A sync job running right now."""
        sync_progress.clear()
        db.upsert_pbs_connection(self.cid, PBS_HAMBURG)
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_datastore_usage(
            pbs_id,
            [{"store": "nas", "total_bytes": 100, "used_bytes": 40, "avail_bytes": 60, "estimated_full_at": None}],
        )
        target = {"storage_id": "pbs", "server": "pbs-hamburg", "fingerprint": "", "datastore": "nas", "namespace": ""}
        db.replace_pve_pbs_targets(self.cid, [target])
        upid = "UPID:pbs-hamburg:0000ABCD:0012F00D:00000002:68F15A40:syncjob:s:sync@pbs:"
        job = {
            "job_id": "s",
            "direction": "pull",
            "store": "copy",
            "ns": "",
            "remote_name": "",
            "remote_host": "",
            "remote_fingerprint": "",
            "remote_store": "nas",
            "remote_ns": "",
            "schedule": "daily",
            "last_run_state": "",
            "last_run_at": None,
            "next_run_at": None,
            "running_since": datetime.now(UTC),
            "running_upid": upid,
        }
        db.replace_pbs_sync_jobs(pbs_id, [job])
        topology_store.refresh_all()
        return pbs_id, upid

    @staticmethod
    def ring(html: str) -> str:
        start = html.rindex("<span", 0, html.index('data-sync-ring="'))
        return "".join(html[start : html.index("</span>", html.index("running-ring-label", start))].split())

    def test_live_sync_progress(self) -> None:
        pbs_id, upid = self.running_sync()
        with mock.patch("app.services.sync_progress.sync_task_state", return_value=(45.31, False)) as state:
            response = self.client.get("/api/clusters/test/sync-progress")
        self.assertEqual(response.json(), {f"{pbs_id}:s": {"percent": 45.31, "finished": False}})
        self.assertEqual(state.call_args.args[1], upid)
        # The page shows that live value.
        self.assertTrue(self.ring(self.page()).endswith(">45%"))

    def test_progress_ring_sits_in_its_sync_line(self) -> None:
        self.running_sync()
        html = self.page()
        line = html[html.index("data-sync-key=") : html.index('class="topo-sync-from"')]
        self.assertIn("data-sync-ring=", line)
        # "Running since" is in the ring's tooltip; no ring outside the lines.
        self.assertIn('data-tooltip="Läuft gerade, seit', line)
        self.assertEqual(html.count("data-sync-ring="), 1)

    def test_page_without_live_value_shows_no_stale_percent(self) -> None:
        self.running_sync()
        ring = self.ring(self.page())
        self.assertIn("is-indeterminate", ring)
        self.assertFalse(ring.endswith("%"))

    def test_placeholder_is_not_running_when_live_data_says_otherwise(self) -> None:
        db.sync_backup_events_for_source(self.cid, "pbs", [_event(100, NOW - timedelta(minutes=30), size=1)])
        with mock.patch("app.web.routes_clusters.running_backup_progress_peek", return_value=({}, True)):
            html = self.client.get("/clusters/test").text
        self.assertNotIn("is-running", html)
        # PVE unreachable: the placeholder is all there is to go on.
        with mock.patch("app.web.routes_clusters.running_backup_progress_peek", return_value=(None, False)):
            html = self.client.get("/clusters/test").text
        self.assertIn("is-running", html)

    def test_running_tile_has_its_disk_bar_on_load(self) -> None:
        # Not only after the first poll: the server-rendered tile carries it too.
        progress = {
            100: {
                "percent": 40,
                "line": "Backup 40%",
                "disks": [
                    {"dev": "scsi0", "storage": "nas3", "size_bytes": 100 * 2**30, "fill": 100},
                    {"dev": "scsi1", "storage": "nas3", "size_bytes": 250 * 2**30, "fill": 20},
                ],
            }
        }
        with mock.patch("app.web.routes_clusters.running_backup_progress_peek", return_value=(progress, True)):
            html = self.client.get("/clusters/test").text
        tile = html.split('class="running-item"', 1)[1].split("</button>", 1)[0]
        self.assertIn("running-item-bar", tile)
        self.assertIn("scsi0 · 100 GB", tile)
        self.assertIn('data-css-fill="20"', tile)
        self.assertEqual(tile.count("is-active"), 1)  # only the disk in progress

    def test_overview_shows_running_replication(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_dashboard

        self.running_sync()
        app = FastAPI()
        app.include_router(routes_dashboard.router)
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            html = TestClient(app).get("/").text
        self.assertIn("Replikation läuft", html)
        self.assertIn("pbs-hamburg | nas → pbs-hamburg | copy", html)  # never a datastore without its PBS

    def test_qdevice_in_the_nodes_tile(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_dashboard

        db.update_cluster_qdevice(self.cid, {"state": "Connected", "host": "10.0.0.9:5403"})
        html = self.page()
        self.assertIn('class="qdevice-tag"', html)
        self.assertIn("QNetd-Host: 10.0.0.9:5403", html)
        app = FastAPI()
        app.include_router(routes_dashboard.router)
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            self.assertIn('class="qdevice-tag"', TestClient(app).get("/").text)
        # Not connected: the tile turns yellow; none: no hint at all.
        db.update_cluster_qdevice(self.cid, {"state": "Disconnected", "host": "10.0.0.9:5403"})
        self.assertIn('class="cluster-stat is-warn"', self.page())
        db.update_cluster_qdevice(self.cid, {})
        self.assertNotIn('class="qdevice-tag"', self.page())

    def test_ha_tag_with_placement(self) -> None:
        db.update_vm_ha(self.cid, {100: {"state": "started", "placement": "only", "nodes": ["pve1 (2)", "pve2"]}})
        html = self.page()
        self.assertIn("ha-tag is-restricted", html)
        self.assertIn("Darf nur laufen auf: pve1 (2), pve2", html)
        self.assertIn("Zustand: gestartet", html)
        # No longer HA-managed: the tag goes.
        db.update_vm_ha(self.cid, {})
        self.assertNotIn("ha-tag", self.page())

    def test_template_tag(self) -> None:
        vms = [{**_vm(100, "tpl-debian"), "is_template": True}, _vm(101, "b")]
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "online"}], vms)
        html = self.page()
        self.assertEqual(html.count('class="kind-tag tpl-tag"'), 1)

    def test_overview_sync_freshness_dot(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_dashboard

        app = FastAPI()
        app.include_router(routes_dashboard.router)
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            html = TestClient(app).get("/").text
        self.assertIn("sync-icon sync-fresh-critical", html)  # never synced
        db.update_cluster_sync_status(self.cid, True, "ok")
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            html = TestClient(app).get("/").text
        self.assertIn("sync-icon sync-fresh-ok", html)
        self.assertNotIn('class="muted cluster-sync-meta"', html)
        self.assertNotIn("health-bar", html)  # the cluster rows say it all
        # The tiles show critical and warnings; no status badge next to the name.
        self.assertNotIn('class="badge ok"', html)
        self.assertNotIn('class="badge warning"', html)
        # One symbol per PBS next to PVE's, one tooltip for all of them.
        db.upsert_pbs_connection(self.cid, PBS_HAMBURG)
        db.update_pbs_sync_status(db.list_pbs_connections(self.cid)[0]["id"], False, "403")
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            html = TestClient(app).get("/").text
        self.assertIn("sync-icon sync-fresh-ok", html)
        self.assertIn("sync-icon sync-fresh-critical", html)
        self.assertEqual(html.count('data-tooltip="PVE:'), 1)
        self.assertIn("PBS pbs-hamburg: letzter Sync", html)

    def test_sync_target_namespaces_come_from_the_current_sync_jobs(self) -> None:
        db.upsert_pbs_connection(self.cid, PBS_HAMBURG)
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        target = {"storage_id": "pbs", "server": "pbs-hamburg", "fingerprint": "", "datastore": "nas", "namespace": ""}
        db.replace_pve_pbs_targets(self.cid, [target])
        job = {
            "job_id": "s",
            "direction": "pull",
            "store": "nas-off",
            "ns": "dresden",
            "remote_name": "",
            "remote_host": "",
            "remote_fingerprint": "",
            "remote_store": "nas",
            "remote_ns": "",
            "schedule": "daily",
            "last_run_state": "OK",
            "last_run_at": datetime.now(UTC),
            "next_run_at": None,
        }
        db.replace_pbs_sync_jobs(pbs_id, [job])
        # A diagram stored by an older version lacks the target connection:
        # it must not hide the namespace from the next sync.
        db.save_cluster_topology(self.cid, '{"columns": [], "edges": [], "lines": []}')
        self.assertEqual(topology_store.sync_target_namespaces(self.cid), {pbs_id: {"nas-off": {"dresden"}}})

    def test_a_guest_whose_backup_is_switched_off_has_no_stale_copy(self) -> None:
        """A retired guest: its backup is off on purpose, so its copies age without anything being wrong."""
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        events = [
            {**_event(100, now - timedelta(days=9)), "storage": "a", "location": "pbs:mgm-pbs-dresden/nas"},
            {**_event(100, now - timedelta(days=13)), "storage": "b", "location": "pbs:pbs-berlin/nas-off/dresden"},
        ]
        db.sync_backup_events_for_source(self.cid, "pbs", events)
        db.update_backup_event_storages(self.cid, events)
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual((row["copy_current"], row["copy_status"]), (0, "warning"))
        db.update_vm_backup_policy(row["id"], "none")
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual((row["copy_count"], row["copy_current"], row["copy_status"]), (2, 2, "ok"))
        self.assertEqual([c["current"] for c in row["copy_history"]], [True, True])

    def test_weekly_sync_keeps_its_copy_counted_longer(self) -> None:
        db.upsert_pbs_connection(self.cid, {**PBS_HAMBURG, "name": "pbs-berlin", "api_url": "https://berlin:8007"})
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        fresh, weekly_copy = now - timedelta(days=1), now - timedelta(days=8)
        events = [
            {**_event(100, fresh), "storage": "a", "location": "pbs:mgm-pbs-dresden/nas"},
            {**_event(100, weekly_copy), "storage": "b", "location": "pbs:pbs-berlin/nas-off/dresden"},
        ]
        db.sync_backup_events_for_source(self.cid, "pbs", events)
        db.update_backup_event_storages(self.cid, events)
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual(row["copy_count"], 2)  # the old copy still exists …
        self.assertEqual(row["copy_current"], 1)  # … but 8 days is too old for the default 7
        job = {
            "job_id": "s",
            "direction": "pull",
            "store": "nas-off",
            "ns": "dresden",
            "remote_name": "dresden",
            "remote_host": "",
            "remote_fingerprint": "",
            "remote_store": "nas",
            "remote_ns": "",
            "schedule": "sat 2:00",
            "last_run_state": "OK",
            "last_run_at": now,
            "next_run_at": None,
        }
        db.replace_pbs_sync_jobs(pbs_id, [job])
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual(row["copy_current"], 2)  # fed weekly: 9 days count
        self.assertEqual([c["current"] for c in row["copy_history"]], [True, True])


class PageQueryTests(DbTestCase):
    """The overview and the cluster page load each thing once."""

    def dashboard(self) -> str:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_dashboard

        app = FastAPI()
        app.include_router(routes_dashboard.router)
        with mock.patch("app.web.routes_dashboard.cached_running_backups", return_value={}):
            response = TestClient(app).get("/")
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_overview_runs_the_vm_query_once(self) -> None:
        from app import db_reports

        counting = mock.Mock(wraps=db_governance.vm_governance_rows)
        with (
            mock.patch.object(db, "vm_governance_rows", counting),
            mock.patch.object(db_reports, "vm_governance_rows", counting),
            mock.patch.object(db_governance, "vm_governance_rows", counting),
        ):
            self.dashboard()
        self.assertEqual(counting.call_count, 1)

    def test_overview_encryption_total_equals_the_full_audit(self) -> None:
        from app.web.routes_dashboard import _encryption_total

        vm_id = self.vm_row(100)["id"]
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_events (vm_id, started_at, status, encrypted, size_bytes) VALUES "
                "(%s, %s, 'ok', TRUE, 10), (%s, %s, 'ok', FALSE, 10), (%s, %s, 'ok', TRUE, 10)",
                (vm_id, NOW, vm_id, NOW - timedelta(days=1), vm_id, NOW - timedelta(days=2)),
            )
            conn.commit()
        self.assertEqual(_encryption_total(db.cluster_summaries()), db.encryption_audit())

    def test_node_names_of_all_clusters_in_one_query(self) -> None:
        self.assertEqual(db.node_names_by_cluster(), {self.cid: ["pve1"]})

    def test_sync_status_cache_is_kept_per_language(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_clusters

        routes_clusters._sync_status_cache.clear()
        app = FastAPI()
        app.include_router(routes_clusters.router)
        client = TestClient(app)
        fetch = mock.Mock(return_value=({}, True))
        with mock.patch.object(routes_clusters, "running_backup_progress_cached", fetch):
            for lang in ("de", "en", "de"):
                with mock.patch.object(routes_clusters, "get_language", return_value=lang):
                    self.assertEqual(client.get("/api/clusters/test/sync-status").status_code, 200)
        self.assertEqual(fetch.call_count, 2)  # de, en; the second de is cached


class RestoreRunStateIconTests(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.web import routes_clusters

        app = FastAPI()
        app.include_router(routes_clusters.router)
        self.client = TestClient(app, follow_redirects=False)

    page = ClusterPageTests.page

    def test_queued_and_running_runs_show_their_state_icon(self) -> None:
        from app import db_restore

        a, b = self.vm_row(100)["id"], self.vm_row(101)["id"]
        db_restore.create_run(a, trigger="manual")
        run_b = db_restore.create_run(b, trigger="scheduled")
        db_restore.update_run(run_b, status="running", percent=42)
        self.assertEqual(db_restore.active_run_by_vm()[a]["status"], "queued")
        self.assertEqual(db_restore.active_run_by_vm()[b], {"status": "running", "percent": 42})
        html = self.page()
        self.assertIn(f'class="run-state run-queued" id="run-state-{a}"', html)
        self.assertIn(f'class="run-state run-running" id="run-state-{b}"', html)
        self.assertIn("42 %", html)  # running percent in the hover

    def test_idle_vm_keeps_an_empty_state_slot(self) -> None:
        html = self.page()
        self.assertIn(f'class="run-state" id="run-state-{self.vm_row(100)["id"]}"', html)


class VmDiskTests(DbTestCase):
    def _sync_with_disks(self) -> None:
        vm = {
            "node_name": "pve1",
            "vmid": 100,
            "name": "a",
            "backup_kind": "daily",
            "last_backup_at": None,
            "disk_bytes": 44 * 1024**3,
            "disks": [
                {"dev": "scsi0", "storage": "fast-ssd", "size_bytes": 20 * 1024**3},
                {"dev": "scsi1", "storage": "bulk-hdd", "size_bytes": 24 * 1024**3},
            ],
        }
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "online"}], [vm])

    def test_governance_rows_expose_disk_sizes(self) -> None:
        self._sync_with_disks()
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual(row["disk_bytes"], 44 * 1024**3)
        self.assertEqual([d["dev"] for d in row["disks"]], ["scsi0", "scsi1"])
        self.assertEqual(row["disks"][0]["storage"], "fast-ssd")

    def test_a_disk_left_out_of_backups_is_remembered_as_such(self) -> None:
        vm = {
            "node_name": "pve1", "vmid": 100, "name": "a", "backup_kind": "daily", "last_backup_at": None,
            "disk_bytes": 3,
            "disks": [
                {"dev": "scsi0", "storage": "s", "size_bytes": 1},
                {"dev": "scsi1", "storage": "s", "size_bytes": 2, "backup": False},
            ],
        }  # fmt: skip
        db.sync_cluster_inventory(self.cid, [{"name": "pve1", "status": "online"}], [vm])
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual([d["in_backup"] for d in row["disks"]], [True, False])

    def test_resync_without_config_keeps_known_disks(self) -> None:
        # A sync whose per-VM config fetch failed carries no disks; it must not
        # wipe the breakdown or total recorded by an earlier successful sync.
        self._sync_with_disks()
        db.sync_cluster_inventory(self.cid, [], [_vm(100, "a")])
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual(len(row["disks"]), 2)
        self.assertEqual(row["disk_bytes"], 44 * 1024**3)

    def test_resync_with_maxdisk_only_keeps_the_sum_of_all_disks(self) -> None:
        # APP04: config fetch failed, PVE's maxdisk is just the boot disk (scsi0).
        self._sync_with_disks()
        db.sync_cluster_inventory(self.cid, [], [{**_vm(100, "a"), "disk_bytes": 20 * 1024**3}])
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual(row["disk_bytes"], 44 * 1024**3)

    def test_disks_replaced_when_layout_changes(self) -> None:
        self._sync_with_disks()
        changed = {
            "node_name": "pve1",
            "vmid": 100,
            "name": "a",
            "backup_kind": "daily",
            "last_backup_at": None,
            "disk_bytes": 10 * 1024**3,
            "disks": [{"dev": "scsi0", "storage": "fast-ssd", "size_bytes": 10 * 1024**3}],
        }
        db.sync_cluster_inventory(self.cid, [], [changed])
        row = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}[100]
        self.assertEqual([d["dev"] for d in row["disks"]], ["scsi0"])
        self.assertEqual(row["disk_bytes"], 10 * 1024**3)


class EncryptionAuditTests(DbTestCase):
    def _backup(self, vmid: int, minutes: int, encrypted: bool | None) -> None:
        row = self.vm_row(vmid)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_events (vm_id, started_at, status, encrypted, size_bytes) "
                "VALUES (%s, %s, 'ok', %s, 10000)",
                (row["id"], NOW - timedelta(minutes=minutes), encrypted),
            )
            conn.commit()

    def test_running_backup_with_unknown_encryption_is_not_counted_as_unencrypted(self) -> None:
        # A running backup has no manifest yet, so its encryption is unknown (NULL).
        # "Not known yet" must not drag the percentage down the way "unencrypted"
        # (FALSE) does: here one encrypted + one unencrypted finished backup = 50%,
        # and the running one is simply out of the tally.
        self._backup(100, 1, True)
        self._backup(100, 2, False)
        self._backup(101, 3, None)  # running: crypt-mode not reported yet
        audit = db_governance.encryption_audit(self.cid)
        self.assertEqual(audit["total_backups"], 2)
        self.assertEqual(audit["encrypted_backups"], 1)
        self.assertEqual(audit["pct_encrypted"], 50)

    def test_all_encrypted_with_a_running_one_reads_as_100(self) -> None:
        # The regression: one encrypted backup + one running (NULL) used to read
        # as 50% ("99% verschlüsselt" at scale). It must read as 100%.
        self._backup(100, 1, True)
        self._backup(101, 2, None)
        self.assertEqual(db_governance.encryption_audit(self.cid)["pct_encrypted"], 100)

    def test_no_known_backups_reads_as_100(self) -> None:
        # Only a running backup (unknown): nothing to judge → 100%, not 0%.
        self._backup(100, 1, None)
        audit = db_governance.encryption_audit(self.cid)
        self.assertEqual(audit["total_backups"], 0)
        self.assertEqual(audit["pct_encrypted"], 100)
