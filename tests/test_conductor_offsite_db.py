"""Stage 4 tables: a route's switch, the sync jobs a route takeover remembers, pull slots and own pulls
(migrations 35, 36). Gated: they TRUNCATE tables."""

import os
import unittest
from datetime import UTC, datetime, timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import psycopg.errors

from app import db
from app.db_migrations import MIGRATIONS

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
ROUTE = {"src_host": "pbs-berlin", "src_store": "nas-a", "src_ns": "", "dst_host": "pbs-frankfurt",
         "dst_store": "nas-off", "dst_ns": "site-a", "remote_name": "berlin"}  # fmt: skip


def setUpModule() -> None:
    db.init_db()


class OffsiteDb(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_route_jobs, conductor_pull_slots, conductor_tasks"
                " RESTART IDENTITY CASCADE"
            )
            conn.commit()
        self.route_id = db.upsert_conductor_route(**ROUTE)

    def test_route_mode_roundtrip_sets_dry_run_since_and_active_since(self) -> None:
        route = db.get_conductor_route(self.route_id)
        self.assertEqual((route["mode"], route["dry_run_since"], route["active_since"]), ("off", None, None))
        db.set_route_mode(self.route_id, "dry_run")
        since = db.get_conductor_route(self.route_id)["dry_run_since"]
        self.assertIsNotNone(since)
        db.set_route_mode(self.route_id, "dry_run")
        self.assertEqual(db.get_conductor_route(self.route_id)["dry_run_since"], since)
        db.set_route_mode(self.route_id, "active")
        route = db.get_conductor_route(self.route_id)
        self.assertEqual(route["mode"], "active")
        self.assertIsNone(route["dry_run_since"])
        active = route["active_since"]
        self.assertIsNotNone(active)
        db.set_route_mode(self.route_id, "active")
        self.assertEqual(db.get_conductor_route(self.route_id)["active_since"], active)
        db.set_route_mode(self.route_id, "dry_run")
        self.assertEqual(db.get_conductor_route(self.route_id)["active_since"], active)  # kept
        self.assertIsNone(db.get_conductor_route(999))

    def test_route_mode_rejects_an_unknown_value(self) -> None:
        with self.assertRaises(ValueError):
            db.set_route_mode(self.route_id, "on")
        with self.assertRaises(psycopg.errors.CheckViolation), db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE conductor_route SET mode = 'on' WHERE id = %s", (self.route_id,))

    def test_a_route_upsert_keeps_the_mode(self) -> None:
        db.set_route_mode(self.route_id, "dry_run")
        db.upsert_conductor_route(**{**ROUTE, "rate_in": "50MiB"})
        self.assertEqual(db.get_conductor_route(self.route_id)["mode"], "dry_run")

    def test_routes_active_is_false_until_one_route_is_active(self) -> None:
        self.assertFalse(db.conductor_routes_active())
        db.set_route_mode(self.route_id, "dry_run")
        self.assertFalse(db.conductor_routes_active())
        db.set_route_mode(self.route_id, "active")
        self.assertTrue(db.conductor_routes_active())

    def test_route_jobs_open_only_hides_restored(self) -> None:
        first = db.remember_route_job(route_id=self.route_id, pbs_host="pbs-frankfurt", kind="sync_job",
                                      job_id="s-1234abcd-0001", original={"schedule": "sat 18:15"}, at=T0)  # fmt: skip
        db.remember_route_job(route_id=self.route_id, pbs_host="pbs-frankfurt", kind="emergency_sync",
                              job_id="bs-esync-0123456789abcdef", original={"owner": "root@pam"}, at=T0)  # fmt: skip
        self.assertEqual(len(db.list_route_jobs(self.route_id)), 2)
        self.assertEqual([r["job_id"] for r in db.list_route_jobs(kind="sync_job")], ["s-1234abcd-0001"])
        db.update_route_job(first, {"schedule": "sat 18:15", "owner": "root@pam"})
        self.assertEqual(db.list_route_jobs(kind="sync_job")[0]["original"]["owner"], "root@pam")
        db.mark_route_job_restored(first, T0 + timedelta(hours=1))
        self.assertEqual([r["kind"] for r in db.list_route_jobs(self.route_id)], ["emergency_sync"])
        self.assertEqual(len(db.list_route_jobs(self.route_id, open_only=False)), 2)
        with self.assertRaises(ValueError):
            db.remember_route_job(route_id=self.route_id, pbs_host="h", kind="prune_job", job_id="x", original={},
                                  at=T0)  # fmt: skip

    def test_a_second_open_row_for_the_same_job_is_refused(self) -> None:
        args = {"route_id": self.route_id, "pbs_host": "pbs-frankfurt", "kind": "sync_job",
                "job_id": "s-1234abcd-0001", "original": {}, "at": T0}  # fmt: skip
        first = db.remember_route_job(**args)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            db.remember_route_job(**args)
        db.mark_route_job_restored(first, T0)
        db.remember_route_job(**args)  # a later takeover remembers it again

    def test_pull_slot_prepare_records_group_and_owner(self) -> None:
        job = "bs-pull-0123456789abcdef-0"
        db.upsert_pull_slot(job_id=job, route_id=self.route_id, pbs_host="pbs-frankfurt", store="nas-off", slot=0,
                            at=T0)  # fmt: skip
        (slot,) = db.list_pull_slots(self.route_id)
        self.assertEqual((slot["grp"], slot["prepared_at"]), ("", None))
        db.prepare_pull_slot(job, ns="site-a", remote_ns="", grp="vm/100", owner="root@pam", at=T0)
        (slot,) = db.list_pull_slots()
        self.assertEqual((slot["ns"], slot["grp"], slot["owner"], slot["prepared_at"]),
                         ("site-a", "vm/100", "root@pam", T0))  # fmt: skip
        with self.assertRaises(ValueError):
            db.prepare_pull_slot("bs-pull-none", ns="", remote_ns="", grp="vm/1", owner="x@y", at=T0)
        db.delete_pull_slot(job)
        self.assertEqual(db.list_pull_slots(), [])

    def test_own_pull_task_keeps_route_and_job(self) -> None:
        task_id = db.record_own_task(pbs_host="pbs-frankfurt", store="nas-off", ns="site-a", grp="vm/100",
                                     kind="sync", upid="UPID:x", started_at=T0, route_id=self.route_id,
                                     job_id="bs-pull-0123456789abcdef-0", src_host="pbs-berlin", src_store="nas-a")  # fmt: skip
        (own,) = db.open_own_tasks()
        self.assertEqual((own["id"], own["route_id"], own["job_id"]), (task_id, self.route_id,
                                                                       "bs-pull-0123456789abcdef-0"))  # fmt: skip
        (listed,) = db.list_own_tasks(T0 - timedelta(days=1))
        self.assertEqual(listed["job_id"], "bs-pull-0123456789abcdef-0")

    def test_an_own_pull_aborted_at_the_window_end_is_interrupted_until_a_pull_completes(self) -> None:
        from app.services.conductor import offsite_observe
        from app.services.conductor.model import State

        where = {"pbs_host": "pbs-b", "store": "store-b", "ns": "", "grp": "vm/100", "kind": "sync"}
        key = ("pbs-b", "store-b", "", "vm/100")
        night = db.record_own_task(**where, upid="UPID:n1", started_at=T0, route_id=self.route_id)
        db.note_own_task(night, "aborted: window_end")  # the abort was sent: counts before it settled
        db.finish_own_task(night, ended_at=T0 + timedelta(hours=8), ok=None,
                           detail="aborted: window_end: interrupted by signal")  # fmt: skip

        def observed() -> dict:
            rows = db.list_own_tasks(T0 - timedelta(days=35))
            return dict(offsite_observe.apply(State(now=T0), rows, [], frozenset(), T0).interrupted_pulls)

        self.assertEqual(observed(), {key: T0 + timedelta(hours=8)})
        nxt = T0 + timedelta(days=1)
        done = db.record_own_task(**where, upid="UPID:n2", started_at=nxt, route_id=self.route_id)
        self.assertEqual(observed(), {})  # resumed: running now
        db.finish_own_task(done, ended_at=nxt + timedelta(hours=3), ok=True)
        self.assertEqual(observed(), {})  # completed: no longer interrupted

    def test_task_history_keeps_the_job_id(self) -> None:
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        cid = db.get_cluster_by_slug("a")["id"]
        db.upsert_pbs_connection(cid, {"name": "pbs-f", "api_url": "https://pbs-frankfurt.example.de:8007",
                                       "api_token_id": "t", "api_token_secret": "s"})  # fmt: skip
        pbs_id = db.list_pbs_connections(cid)[0]["id"]
        task = {"upid": "UPID:y", "kind": "sync", "store": "nas-off", "ns": "site-a", "group": "", "started": T0,
                "ended": None, "ok": None, "user": "root@pam", "job_id": "s-1234abcd-0001"}  # fmt: skip
        db.upsert_pbs_tasks(pbs_id, [task])
        db.upsert_pbs_tasks(pbs_id, [{**task, "ended": T0 + timedelta(hours=1), "ok": True}])
        (row,) = db.list_pbs_tasks([pbs_id], T0 - timedelta(days=1))
        self.assertEqual((row["job_id"], row["ok"]), ("s-1234abcd-0001", True))

    def test_migrations_35_and_36_are_idempotent(self) -> None:
        db.set_route_mode(self.route_id, "active")
        db.remember_route_job(route_id=self.route_id, pbs_host="pbs-frankfurt", kind="sync_job",
                              job_id="s-1234abcd-0001", original={"schedule": "sat 18:15"}, at=T0)  # fmt: skip
        before = (db.get_conductor_route(self.route_id), db.list_route_jobs())
        statements = [stmt for version, _d, stmts in MIGRATIONS if version in (35, 36) for stmt in stmts]
        self.assertTrue(statements)
        for _ in range(2):
            with db.connect() as conn, conn.cursor() as cur:
                for stmt in statements:
                    cur.execute(stmt)
                conn.commit()
        self.assertEqual((db.get_conductor_route(self.route_id), db.list_route_jobs()), before)
        # stage 4 owns 35-37 (stage 5 adds 38 after it)
        self.assertEqual({v for v, _d, _s in MIGRATIONS if 35 <= v <= 37}, {35, 36})


class SyncJobRuns(unittest.TestCase):
    def test_runs_of_named_jobs_only_finished(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        cid = db.get_cluster_by_slug("a")["id"]
        db.upsert_pbs_connection(cid, {"name": "pbs-f", "api_url": "https://pbs-frankfurt.example.de:8007",
                                       "api_token_id": "t", "api_token_secret": "s"})  # fmt: skip
        pbs_id = db.list_pbs_connections(cid)[0]["id"]
        base = {"kind": "sync", "store": "nas-off", "ns": "", "group": "", "started": T0, "ok": True, "user": "u"}
        db.upsert_pbs_tasks(pbs_id, [
            {**base, "upid": "UPID:e", "ended": T0 + timedelta(hours=1), "job_id": "bs-esync-0123456789abcdef"},
            {**base, "upid": "UPID:r", "ended": None, "job_id": "bs-esync-0123456789abcdef"},
            {**base, "upid": "UPID:o", "ended": T0 + timedelta(hours=1), "job_id": "s-1234abcd-0001"},
        ])  # fmt: skip
        rows = db.list_sync_job_runs([pbs_id], T0 - timedelta(days=1), {"bs-esync-0123456789abcdef"})
        self.assertEqual([r["upid"] for r in rows], ["UPID:e"])
