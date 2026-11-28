"""Database tests for scheduled jobs and the PBS task history (gated: they
TRUNCATE tables)."""

import json
import os
import unittest
from datetime import UTC, datetime, timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db


def setUpModule() -> None:
    db.init_db()


def _pbs(cluster_id: int, name: str) -> int:
    db.upsert_pbs_connection(
        cluster_id,
        {"name": name, "api_url": f"https://{name}.example.de:8007", "api_token_id": "t", "api_token_secret": "s"},
    )
    return next(c["id"] for c in db.list_pbs_connections(cluster_id) if c["name"] == name)


def _pbs_job(job_id: str, kind: str = "prune") -> dict:
    return {
        "kind": kind,
        "job_id": job_id,
        "store": "store-a",
        "ns": "",
        "schedule": "daily",
        "enabled": True,
        "comment": "",
        "raw": {"id": job_id},
    }


class ConductorDbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, scheduled_jobs RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        db.create_cluster("B", "b", "https://pve-b.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("a")["id"]
        self.other = db.get_cluster_by_slug("b")["id"]

    def test_replace_is_idempotent_and_can_keep_other_kinds(self) -> None:
        pbs_id = _pbs(self.cid, "pbs-a")
        jobs = [_pbs_job("p1"), _pbs_job("v1", "verify")]
        db.replace_scheduled_jobs(("pbs", pbs_id), jobs)
        db.replace_scheduled_jobs(("pbs", pbs_id), jobs)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM scheduled_jobs")
            self.assertEqual(cur.fetchone()["n"], 2)
        db.replace_scheduled_jobs(("pbs", pbs_id), [_pbs_job("p2")], kinds={"prune"})
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT job_id FROM scheduled_jobs ORDER BY job_id")
            self.assertEqual([r["job_id"] for r in cur.fetchall()], ["p2", "v1"])

    def test_list_returns_pve_jobs_and_pbs_jobs_of_the_topology(self) -> None:
        own = _pbs(self.cid, "pbs-a")
        foreign = _pbs(self.other, "pbs-b")
        unrelated = _pbs(self.other, "pbs-c")
        pve = {
            "kind": "backup",
            "job_id": "backup-a",
            "storage": "store-a",
            "schedule": "02:00",
            "enabled": True,
            "comment": "",
            "node": "",
            "vmids": [100, 101],
            "raw": {},
        }
        db.replace_scheduled_jobs(("cluster", self.cid), [pve])
        db.replace_scheduled_jobs(("cluster", self.other), [{**pve, "job_id": "elsewhere"}])
        db.replace_scheduled_jobs(("pbs", own), [_pbs_job("own")])
        db.replace_scheduled_jobs(("pbs", foreign), [_pbs_job("foreign")])
        db.replace_scheduled_jobs(("pbs", unrelated), [_pbs_job("unrelated")])
        topology = {
            "columns": [[{"conn_id": own, "stores": []}]],
            "edges": [{"kind": "sync", "pbs_id": foreign, "to_conn_id": own}],
        }
        db.save_cluster_topology(self.cid, json.dumps(topology))
        listed = db.list_scheduled_jobs(self.cid)
        self.assertEqual(sorted(j["job_id"] for j in listed), ["backup-a", "foreign", "own"])
        backup = next(j for j in listed if j["job_id"] == "backup-a")
        self.assertEqual(backup["vmids"], [100, 101])

    def test_tasks_upsert_list_and_prune(self) -> None:
        pbs_id = _pbs(self.cid, "pbs-a")
        now = datetime.now(UTC).replace(microsecond=0)

        def task(upid: str, started: datetime, ended=None, ok=None) -> dict:
            return {
                "upid": upid,
                "kind": "backup",
                "store": "store-a",
                "ns": "",
                "group": "vm/100",
                "started": started,
                "ended": ended,
                "ok": ok,
                "user": "u@pbs",
            }

        db.upsert_pbs_tasks(pbs_id, [task("new", now - timedelta(hours=1)), task("old", now - timedelta(days=40))])
        db.upsert_pbs_tasks(pbs_id, [task("new", now - timedelta(hours=1), now, True)])
        listed = db.list_pbs_tasks([pbs_id], now - timedelta(days=1))
        self.assertEqual([t["upid"] for t in listed], ["new"])
        self.assertIs(listed[0]["ok"], True)
        self.assertEqual(listed[0]["group"], "vm/100")
        self.assertEqual(db.list_pbs_tasks([], now - timedelta(days=1)), [])
        self.assertEqual(db.last_pbs_task_start(pbs_id), now - timedelta(hours=1))
        db.prune_pbs_tasks(now - timedelta(days=35))
        self.assertEqual(len(db.list_pbs_tasks([pbs_id], now - timedelta(days=100))), 1)

    def test_deleting_a_pbs_or_cluster_drops_its_jobs(self) -> None:
        pbs_id = _pbs(self.cid, "pbs-a")
        db.replace_scheduled_jobs(("pbs", pbs_id), [_pbs_job("p1")])
        db.replace_scheduled_jobs(("cluster", self.other), [_pbs_job("c1", "backup")])
        db.delete_pbs_connection(pbs_id)
        db.delete_cluster("b")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM scheduled_jobs")
            self.assertEqual(cur.fetchone()["n"], 0)

    def test_oldest_unfinished_task_start_is_capped(self) -> None:
        pbs_id = _pbs(self.cid, "pbs-a")
        now = datetime.now(UTC).replace(microsecond=0)
        base = {"kind": "gc", "store": "store-a", "ns": "", "group": "", "user": "u"}
        db.upsert_pbs_tasks(
            pbs_id,
            [
                {**base, "upid": "stuck", "started": now - timedelta(days=60), "ended": None, "ok": None},
                {**base, "upid": "long", "started": now - timedelta(days=10), "ended": None, "ok": None},
                {**base, "upid": "done", "started": now - timedelta(days=12), "ended": now, "ok": True},
            ],
        )
        self.assertEqual(
            db.oldest_unfinished_pbs_task_start(pbs_id, now - timedelta(days=35)), now - timedelta(days=10)
        )
        self.assertIsNone(db.oldest_unfinished_pbs_task_start(pbs_id, now))

    def test_events_carry_current_node_and_storages(self) -> None:
        now = datetime.now(UTC)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO nodes (cluster_id, name, status) VALUES (%s, 'n1', 'online')", (self.cid,))
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'n1', 100, 'vm', 'daily')"
                " RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            for days in (1, 20):
                cur.execute(
                    "INSERT INTO backup_events (vm_id, started_at, finished_at, status, storages)"
                    " VALUES (%s, %s, %s, 'ok', ARRAY['pbs-a'])",
                    (vm_id, now - timedelta(days=days), now - timedelta(days=days) + timedelta(minutes=5)),
                )
            conn.commit()
        events = db.list_collision_events(self.cid, now - timedelta(days=7))
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["vmid"], events[0]["node"], events[0]["storages"]), (100, "n1", ["pbs-a"]))
        self.assertEqual(db.list_collision_events(self.other, now - timedelta(days=7)), [])

    def test_pbs_names_one_query(self) -> None:
        pid = _pbs(self.cid, "pbs-a")
        self.assertEqual(
            db.pbs_connection_labels([pid, 999]), {pid: {"name": "pbs-a", "api_url": "https://pbs-a.example.de:8007"}}
        )
        self.assertEqual(db.pbs_connection_labels([]), {})
