"""Inherited run settings: the migration to "empty = inherit", the app defaults in the settings store and the
settings tab that edits them (gated: database tests truncate tables)."""

import json
import os
import unittest
from datetime import time
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, db_migrations
from app.services.conductor import app_defaults
from app.services.conductor import settings as chain
from app.web import auth
from app.web.routes_settings import router

ADMIN = {"x-forwarded-email": "alice@example.com"}
OPERATOR = {"x-forwarded-email": "carol@example.com", "x-forwarded-groups": "it-operations"}
VIEWER = {"x-forwarded-email": "bob@example.com"}
VERSION = 24
APP_KEYS = {f"conductor.{f}" for f in chain.APP_FIELDS}  # (the audit log also holds events named conductor.<x>)


def setUpModule() -> None:
    db.init_db()


def _clear() -> None:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "TRUNCATE clusters, conductor_cluster, conductor_datastore, conductor_namespace, conductor_pbs"
            " RESTART IDENTITY CASCADE"
        )
        cur.execute("DELETE FROM app_settings WHERE key LIKE 'conductor.%'")
        conn.commit()


class MigrationTestCase(unittest.TestCase):
    """24: what a row stores that equals the built-in constant becomes empty (it inherits), the rest stays;
    no effective value changes."""

    def setUp(self) -> None:
        _clear()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        db.create_cluster("B", "b", "https://pve-b.example.de:8006", "secret")
        db.create_cluster("C", "c", "https://pve-c.example.de:8006", "secret")
        self.ids = [db.get_cluster_by_slug(s)["id"] for s in "abc"]
        self.addCleanup(db_migrations.run_migrations)  # the schema stays as the code expects it

    def old_shape(self) -> None:
        """Put the tables back as they were before the migration (they are empty)."""
        with db.connect() as conn, conn.cursor() as cur:
            for table, column, default in (
                ("conductor_cluster", "start_time", "'18:30'"),
                ("conductor_cluster", "night_end", "'07:00'"),
                ("conductor_cluster", "weekly_day", "4"),
                ("conductor_datastore", "gc_interval_days", "7"),
                ("conductor_datastore", "verify_recheck_days", "30"),
                ("conductor_pbs", "pulls_per_direction", "1"),
            ):
                cur.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT {default}")
                cur.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET NOT NULL")
            cur.execute("DELETE FROM schema_migrations WHERE version = %s", (VERSION,))
            conn.commit()

    def effective(self, app: dict | None = None) -> dict:
        """What every cluster, datastore and PBS resolves to now (through the chain)."""
        pbs = db.list_conductor_pbs()
        return {
            "clusters": {
                c["cluster_id"]: tuple(
                    chain.resolve_cluster_value(f, c, app).value for f in ("start_time", "night_end", "weekly_day")
                )
                for c in db.list_conductor_clusters()
            },
            "datastores": {
                (d["pbs_host"], d["store"]): (
                    chain.resolve_gc_interval(d, pbs.get(d["pbs_host"]), app).value,
                    chain.resolve_verify_recheck(d, pbs.get(d["pbs_host"]), app).value,
                )
                for d in db.list_conductor_datastores()
            },
            "pbs": {h: chain.resolve_pulls(r, app).value for h, r in pbs.items()},
        }

    def test_the_migration_changes_no_effective_value_and_inherits_what_equals_the_builtin(self) -> None:
        self.old_shape()
        with db.connect() as conn, conn.cursor() as cur:
            for cid, start, end, day in zip(
                self.ids, ("18:30", "19:45", "18:30"), ("07:00", "07:00", "06:15"), (4, 4, 0), strict=True
            ):
                cur.execute(
                    "INSERT INTO conductor_cluster (cluster_id, mode, start_time, night_end, weekly_day)"
                    " VALUES (%s, 'dry_run', %s, %s, %s)",
                    (cid, start, end, day),
                )
            for store, gc, verify in (("s1", 7, 30), ("s2", 14, 30), ("s3", 7, 90), ("s4", 1, 1)):
                cur.execute(
                    "INSERT INTO conductor_datastore (pbs_host, store, gc_interval_days, verify_recheck_days)"
                    " VALUES ('pbs-a.example.de', %s, %s, %s)",
                    (store, gc, verify),
                )
            cur.execute(
                "INSERT INTO conductor_pbs (pbs_host, pulls_per_direction) VALUES ('pbs-a.example.de', 1),"
                " ('pbs-b.example.de', 3)"
            )
            conn.commit()
        # Before: the stored number is the value (the old code read the column directly).
        expected = {
            "clusters": {
                self.ids[0]: ("18:30", "07:00", 4),
                self.ids[1]: ("19:45", "07:00", 4),
                self.ids[2]: ("18:30", "06:15", 0),
            },
            "datastores": {
                ("pbs-a.example.de", "s1"): (7, 30),
                ("pbs-a.example.de", "s2"): (14, 30),
                ("pbs-a.example.de", "s3"): (7, 90),
                ("pbs-a.example.de", "s4"): (1, 1),
            },
            "pbs": {"pbs-a.example.de": 1, "pbs-b.example.de": 3},
        }
        self.assertEqual(db_migrations.run_migrations(), [VERSION])
        self.assertEqual(self.effective(), expected)
        # What equalled the built-in constant is empty now: it follows the defaults from here on.
        by_cluster = {c["cluster_id"]: c for c in db.list_conductor_clusters()}
        self.assertEqual(
            [(c["start_time"], c["night_end"], c["weekly_day"]) for c in by_cluster.values()],
            [(None, None, None), (time(19, 45), None, None), (None, time(6, 15), 0)],
        )
        stores = {d["store"]: (d["gc_interval_days"], d["verify_recheck_days"]) for d in db.list_conductor_datastores()}
        self.assertEqual(stores, {"s1": (None, None), "s2": (14, None), "s3": (None, 90), "s4": (1, 1)})
        self.assertEqual(
            {h: r["pulls_per_direction"] for h, r in db.list_conductor_pbs().items()},
            {"pbs-a.example.de": None, "pbs-b.example.de": 3},
        )
        # ... which is the point: an app default now reaches the inherited ones and only those.
        moved = self.effective({"start_time": "20:00", "gc_interval_days": 10, "pulls_per_direction": 2})
        self.assertEqual(moved["clusters"][self.ids[0]], ("20:00", "07:00", 4))
        self.assertEqual(moved["clusters"][self.ids[1]], ("19:45", "07:00", 4))
        self.assertEqual(moved["datastores"][("pbs-a.example.de", "s1")], (10, 30))
        self.assertEqual(moved["datastores"][("pbs-a.example.de", "s2")], (14, 30))
        self.assertEqual(moved["pbs"], {"pbs-a.example.de": 2, "pbs-b.example.de": 3})

    def test_the_migration_is_idempotent(self) -> None:
        db.set_conductor_cluster(self.ids[0], mode="dry_run", start_time="19:00")
        db.set_conductor_datastore("pbs-a.example.de", "s1", gc_interval_days=3)
        before = (db.list_conductor_clusters(), db.list_conductor_datastores())
        (statements,) = [s for v, _d, s in db_migrations.MIGRATIONS if v == VERSION]
        with db.connect() as conn, conn.cursor() as cur:
            for _ in range(2):
                for statement in statements:
                    cur.execute(statement)
            conn.commit()
        self.assertEqual((db.list_conductor_clusters(), db.list_conductor_datastores()), before)
        self.assertEqual(db_migrations.run_migrations(), [])  # and the ledger has it


class AppDefaultsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        _clear()

    def keys(self) -> dict[str, str]:
        return db.get_settings_dict("conductor.")

    def audit(self) -> list[tuple[str, str, str, str]]:
        return [
            (e["actor"], e["key"], e["old_value"], e["new_value"])
            for e in db.list_settings_audit_entries(30)
            if e["key"] in APP_KEYS
        ]

    def test_nothing_stored_means_the_builtin(self) -> None:
        self.assertEqual(app_defaults.load(), {})

    def test_round_trip_and_audit(self) -> None:
        changed = app_defaults.save(
            "retention",
            {"retention_daily": {"keep-daily": 14}, "retention_weekly": None, "retention_offsite": None},
            "alice",
        )
        self.assertEqual(changed, ["conductor.retention_daily"])
        self.assertEqual(self.keys(), {"conductor.retention_daily": '{"keep-daily": 14}'})
        self.assertEqual(app_defaults.load(), {"retention_daily": {"keep-daily": 14}})
        self.assertEqual(self.audit()[0], ("alice", "conductor.retention_daily", "", '{"keep-daily": 14}'))
        # Saving the same again changes nothing and writes no audit entry.
        before = len(self.audit())
        self.assertEqual(app_defaults.save("retention", {"retention_daily": {"keep-daily": 14}}, "alice"), [])
        self.assertEqual(len(self.audit()), before)

    def test_a_value_equal_to_the_builtin_is_not_stored_unless_it_was_before(self) -> None:
        values = {"gc_interval_days": chain.GC_INTERVAL_DAYS, "verify_recheck_days": chain.VERIFY_RECHECK_DAYS}
        self.assertEqual(app_defaults.save("maintenance", values, "alice"), [])
        self.assertEqual(self.keys(), {})
        app_defaults.save("maintenance", {"gc_interval_days": 3, "verify_recheck_days": 30}, "alice")
        self.assertEqual(self.keys(), {"conductor.gc_interval_days": "3"})
        # Back to the built-in number: a key that is stored is changed (it was a choice), not dropped.
        app_defaults.save("maintenance", values, "alice")
        self.assertEqual(self.keys(), {"conductor.gc_interval_days": "7"})
        app_defaults.reset("maintenance", "alice")
        self.assertEqual(self.keys(), {})

    def test_reset_removes_the_groups_keys_and_audits_them(self) -> None:
        app_defaults.save("day", {"start_time": "19:00", "night_end": "06:00", "weekly_day": 2}, "alice")
        app_defaults.save("maintenance", {"gc_interval_days": 3}, "alice")
        self.assertEqual(len(self.keys()), 4)
        self.assertEqual(
            sorted(app_defaults.reset("day", "bob")), sorted(f"conductor.{f}" for f in app_defaults.GROUPS["day"])
        )
        self.assertEqual(self.keys(), {"conductor.gc_interval_days": "3"})  # the other group stays
        self.assertIn(("bob", "conductor.start_time", "19:00", ""), self.audit())
        self.assertEqual(app_defaults.load(), {"gc_interval_days": 3})

    def test_a_group_name_that_does_not_exist_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            app_defaults.save("bogus", {}, "alice")


class SettingsTabTestCase(unittest.TestCase):
    def setUp(self) -> None:
        _clear()
        for target in (
            mock.patch.object(auth, "ADMINS", auth.parse_names("alice@example.com")),
            mock.patch.object(auth, "OPERATORS", auth.parse_names("it-operations")),
        ):
            target.start()
            self.addCleanup(target.stop)
        app = FastAPI()
        app.add_middleware(auth.RoleMiddleware)
        app.include_router(router)
        self.client = TestClient(app, follow_redirects=False)

    def post(self, group: str, data: dict, headers: dict | None = None):
        return self.client.post(f"/settings/conductor/{group}", data=data, headers=headers or ADMIN)

    def test_only_admins_may_save(self) -> None:
        for headers in (VIEWER, OPERATOR):
            self.assertEqual(self.post("maintenance", {"gc_interval_days": "3"}, headers).status_code, 403)
        self.assertEqual(db.get_settings_dict("conductor."), {})

    def test_every_group_saves_through_the_audited_path_and_resets(self) -> None:
        windows = {
            "win_from_day": ["1", "5"], "win_from_time": ["20:00", "10:00"],
            "win_to_day": ["2", "6"], "win_to_time": ["06:00", "10:00"],
        }  # fmt: skip
        posts = {
            "retention": {"ret.daily.keep-daily": "14", "ret.weekly.keep-weekly": "3", "ret.offsite.keep-last": "2"},
            "maintenance": {"gc_interval_days": "3", "verify_recheck_days": "20", "verify_every_days": "7"},
            "day": {"start_time": "19:00", "night_end": "06:00", "weekly_day": "0"},
            "sync": windows
            | {"cycle_day": "3", "cycle_time": "09:00", "pulls_per_direction": "2", "pulls_per_link": "1"},
        }
        for group, data in posts.items():
            response = self.post(group, data)
            self.assertEqual((response.status_code, response.headers["location"]), (303, "/settings#conductor"), group)
        app = app_defaults.load()
        self.assertEqual(
            app,
            {
                "retention_daily": {"keep-daily": 14},
                "retention_weekly": {"keep-weekly": 3},
                "retention_offsite": {"keep-last": 2},
                "gc_interval_days": 3,
                "verify_recheck_days": 20,
                "verify_every_days": 7,
                "start_time": "19:00",
                "night_end": "06:00",
                "weekly_day": 0,
                "windows": [
                    {"from": [1, "20:00"], "to": [2, "06:00"]},
                    {"from": [5, "10:00"], "to": [6, "10:00"]},
                ],
                "cycle_start": [3, "09:00"],
                "pulls_per_direction": 2,
                "pulls_per_link": 1,
            },
        )
        audited = {e["key"] for e in db.list_settings_audit_entries(60) if e["key"] in APP_KEYS}
        self.assertEqual(audited, APP_KEYS)
        for group in posts:
            self.assertEqual(self.post(group, {"reset": "1"}).status_code, 303)
        self.assertEqual(db.get_settings_dict("conductor."), {})

    def test_validation(self) -> None:
        for group, data in (
            ("maintenance", {"gc_interval_days": "0"}),
            ("maintenance", {"gc_interval_days": "31"}),
            ("maintenance", {"gc_interval_days": "91"}),
            ("maintenance", {"verify_recheck_days": "366"}),
            ("maintenance", {"verify_every_days": "0"}),
            ("maintenance", {"verify_every_days": "91"}),
            ("maintenance", {"gc_interval_days": "x"}),
            ("day", {"start_time": "24:00"}),
            ("day", {"night_end": "7"}),
            ("day", {"weekly_day": "7"}),
            ("retention", {"ret.daily.keep-daily": "1000"}),
            ("retention", {"ret.daily.keep-daily": "-1"}),
            ("sync", {"pulls_per_direction": "0"}),
            ("sync", {"pulls_per_direction": "9"}),
            ("sync", {"cycle_day": "3"}),  # half a cycle
            (
                "sync",
                {"win_from_day": ["1"], "win_from_time": ["25:00"], "win_to_day": ["2"], "win_to_time": ["06:00"]},
            ),
            (
                "sync",
                {"win_from_day": ["1", "2"], "win_from_time": ["20:00"], "win_to_day": ["2"], "win_to_time": ["06:00"]},
            ),
        ):
            self.assertEqual(self.post(group, data).status_code, 400, (group, data))
        self.assertEqual(self.post("bogus", {}).status_code, 404)
        self.assertEqual(db.get_settings_dict("conductor."), {})

    def test_the_tab_shows_the_values_and_a_key_of_json_stays_json(self) -> None:
        self.post("retention", {"ret.daily.keep-daily": "14"})
        self.assertEqual(
            json.loads(db.get_settings_dict("conductor.")["conductor.retention_daily"]), {"keep-daily": 14}
        )


class SettingsTabMarkupTestCase(unittest.TestCase):
    """The four boxes of the tab: short button labels (the long wording stays as the tooltip), and a reset that
    is not held back by the fields it throws away."""

    def test_every_reset_button_is_short_and_skips_validation(self) -> None:
        from pathlib import Path

        source = (Path(__file__).parent.parent / "templates" / "settings.html").read_text()
        resets = [line for line in source.splitlines() if 'name="reset" value="1"' in line and "run_reset" in line]
        self.assertEqual(len(resets), 4)
        for line in resets:
            self.assertIn("formnovalidate", line)
            self.assertIn("settings.run_reset_short", line)
            self.assertIn("title=\"{{ t('settings.run_reset') }}\"", line)
