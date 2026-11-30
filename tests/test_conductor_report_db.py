"""Conductor activity for the reports (stage 5): migration 38, the day roll-up, the section's queries.
DB-gated (truncates tables). Neutral names only."""

import os
import unittest
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db, db_conductor_report, db_migrations
from app.services import conductor_report

TZ = "Europe/Berlin"
HOST = "pbs-a.example.com"
NOW = datetime.now(UTC).replace(microsecond=0)
# Noon of the previous local day: decisions a few minutes after it stay on that day whatever the wall clock
# (NOW - 1 day crosses midnight when the suite runs at 23:59 local).
YESTERDAY = datetime.combine(
    NOW.astimezone(ZoneInfo(TZ)).date() - timedelta(days=1), time(12), ZoneInfo(TZ)
).astimezone(UTC)


def setUpModule() -> None:
    db.init_db()


def decision(at, kind="start_gc", reason="gc_running", mode="active", store="store-a"):
    return {
        "decided_at": at,
        "cluster_id": None,
        "pbs_host": HOST,
        "store": store,
        "ns": "",
        "grp": "",
        "node": "",
        "kind": kind,
        "reason": reason,
        "virtual_start": at,
        "virtual_end": at,
        "mode": mode,
        "upid": "",
        "route_id": None,
        "aborted_at": None,
        "ended": True,
        "src_host": "",
        "src_store": "",
    }


class ReportDb(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_decisions, conductor_decision_days, conductor_tasks RESTART IDENTITY CASCADE"
            )
            conn.commit()

    def days(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT day, store, kind, reason, n FROM conductor_decision_days ORDER BY day, store, kind, reason"
            )
            return [tuple(r.values()) for r in cur.fetchall()]

    def test_migration_38_is_idempotent(self) -> None:
        self.addCleanup(db_migrations.run_migrations)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conductor_decision_days (day, pbs_host, store, kind, reason, n)"
                " VALUES ('2026-11-01', %s, 'store-a', 'start_gc', 'gc_running', 3)",
                (HOST,),
            )
            cur.execute("DELETE FROM schema_migrations WHERE version = 38")
            conn.commit()
        before = self.days()
        self.assertEqual(db_migrations.run_migrations(), [38])
        self.assertEqual(self.days(), before)
        with db.connect() as conn, conn.cursor() as cur:  # and from scratch
            cur.execute("DROP TABLE conductor_decision_days")
            cur.execute("DELETE FROM schema_migrations WHERE version = 38")
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [38])
        self.assertEqual(self.days(), [])
        db.init_db()  # db_core's mirror runs again without harm
        self.assertEqual(self.days(), [])

    def test_rollup_replaces_recent_days_and_keeps_older_ones(self) -> None:
        old_day = NOW.date() - timedelta(days=20)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conductor_decision_days (day, pbs_host, store, kind, reason, n)"
                " VALUES (%s, %s, 'store-a', 'start_gc', 'gc_running', 4)",
                (old_day, HOST),
            )
            conn.commit()
        yesterday = YESTERDAY
        db.insert_conductor_decisions(
            [
                decision(yesterday),
                decision(yesterday + timedelta(minutes=1)),
                decision(yesterday, mode="dry_run"),  # the dry run's rows are not counted
                decision(yesterday, kind="restore_test", reason="restore_wait_gc"),
            ]
        )
        conductor_report.rollup(NOW)
        conductor_report.rollup(NOW)  # idempotent
        local = yesterday.astimezone(conductor_report.ZoneInfo(TZ)).date()
        rows = self.days()
        self.assertIn((old_day, "store-a", "start_gc", "gc_running", 4), rows)
        self.assertIn((local, "store-a", "start_gc", "gc_running", 2), rows)
        self.assertIn((local, "store-a", "restore_test", "restore_wait_gc", 1), rows)
        db.insert_conductor_decisions([decision(yesterday + timedelta(minutes=2))])
        conductor_report.rollup(NOW)
        self.assertIn((local, "store-a", "start_gc", "gc_running", 3), self.days())
        self.assertIn((old_day, "store-a", "start_gc", "gc_running", 4), self.days())

    def test_concurrent_rollups_do_not_collide(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        yesterday = YESTERDAY
        db.insert_conductor_decisions([decision(yesterday + timedelta(seconds=i)) for i in range(20)])
        with ThreadPoolExecutor(max_workers=6) as pool:
            for future in [pool.submit(conductor_report.rollup, NOW) for _ in range(12)]:
                future.result()  # a primary-key violation would raise here
        local = yesterday.astimezone(conductor_report.ZoneInfo(TZ)).date()
        self.assertIn((local, "store-a", "start_gc", "gc_running", 20), self.days())

    def test_section_is_none_before_the_horizon(self) -> None:
        start = NOW - timedelta(days=conductor_report.REPORT_HORIZON_DAYS + 1)
        task_id = db.record_own_task(pbs_host=HOST, store="store-a", kind="gc", started_at=start + timedelta(hours=1))
        db.finish_own_task(task_id, ended_at=start + timedelta(hours=2), ok=True)
        self.assertIsNone(conductor_report.section(start, start + timedelta(days=30), now=NOW, tz=TZ))

    def test_section_reads_tasks_holds_and_events(self) -> None:
        start = NOW - timedelta(days=5)
        task_id = db.record_own_task(pbs_host=HOST, store="store-a", kind="gc", started_at=start + timedelta(hours=1))
        db.finish_own_task(task_id, ended_at=start + timedelta(hours=2), ok=True)
        db.insert_conductor_decisions([decision(start + timedelta(hours=3), kind="start_verify", reason="gc_running")])
        marker = f"pbs-{uuid.uuid4().hex[:8]}.example.com"  # the audit log is append-only: earlier entries stay
        db.append_audit_event("alice@example.com", "conductor.switch", marker, "running -> stop")
        section = conductor_report.section(start, datetime.now(UTC) + timedelta(minutes=1), now=NOW, tz=TZ)
        (store,) = section["datastores"]
        self.assertEqual([(r["kind"], r["ok"], r["held"]) for r in store["rows"]], [("verify", 0, 1), ("gc", 1, 0)])
        mine = [(e["event"], e["change"]) for e in section["events"] if e["target"] == marker]
        self.assertEqual(mine, [("switch", "running → stop")])
        self.assertIsNone(conductor_report.section(NOW - timedelta(days=60), NOW - timedelta(days=50), now=NOW, tz=TZ))

    def test_section_lists_sentinels_own_backups_and_the_clusters_takeover(self) -> None:
        # stage 3: an own backup in conductor_tasks (kind backup) and a node-busy hold of a start_backup
        start = NOW - timedelta(days=3)
        common = {"node": "pve1", "pbs_host": HOST, "store": "store-a", "ns": "", "grp": "vm/100"}
        db.record_own_backup(cluster_id=1, vmid=100, started_at=start, ended_at=start + timedelta(minutes=9),
                             ok=False, detail="vzdump failed", **common)  # fmt: skip
        db.record_own_backup(cluster_id=1, vmid=100, started_at=start + timedelta(hours=1),
                             ended_at=start + timedelta(hours=1, minutes=9), ok=True, **common)  # fmt: skip
        db.insert_conductor_decisions([decision(start + timedelta(hours=2), kind="start_backup", reason="node_busy")])
        marker = f"pve-{uuid.uuid4().hex[:8]}"
        db.append_audit_event("alice@example.com", "conductor.cluster_activate", marker,
                              "mode dry_run -> active; disabled: backup-aa; emergency created: -;"
                              " confirmed dropped pairs: -")  # fmt: skip
        section = conductor_report.section(start, datetime.now(UTC) + timedelta(minutes=1), now=NOW, tz=TZ)
        (store,) = section["datastores"]
        self.assertEqual(
            [(r["kind"], r["ok"], r["failed"], r["held"], r["pct"]) for r in store["rows"]], [("backup", 1, 0, 1, 100)]
        )
        mine = [(e["event"], e["change"]) for e in section["events"] if e["target"] == marker]
        self.assertEqual(mine, [("cluster_activate", "dry_run → active"), ("pve_jobs_off", "backup-aa")])
        self.assertNotIn("vzdump failed", repr(section))

    def test_queries_take_the_half_open_period(self) -> None:
        start = NOW - timedelta(days=2)
        for at in (start - timedelta(seconds=1), start, NOW):
            db.record_own_task(pbs_host=HOST, store="store-a", kind="prune", started_at=at)
        self.assertEqual(len(db_conductor_report.own_tasks_between(start, NOW)), 1)
        self.assertEqual(db_conductor_report.decision_days_between(date(2026, 1, 1), date(2026, 1, 2)), [])
