"""Database tests for scheduled jobs and the PBS task history (gated: they
TRUNCATE tables)."""

import json
import os
import unittest
from datetime import UTC, datetime, timedelta

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import psycopg.errors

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

    def test_backup_paces_are_the_finished_ok_runs_with_a_throughput(self) -> None:
        now = datetime.now(UTC)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'n1', 100, 'vm', 'daily')"
                " RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            for days, status, bps in (
                (1, "ok", 300),
                (2, "ok", 200),
                (3, "failed", 900),
                (4, "ok", None),
                (90, "ok", 5),
            ):
                cur.execute(
                    "INSERT INTO backup_events (vm_id, started_at, status, throughput_bps) VALUES (%s, %s, %s, %s)",
                    (vm_id, now - timedelta(days=days), status, bps),
                )
            conn.commit()
        rows = db.backup_paces(self.cid, now - timedelta(days=60))
        self.assertEqual([(r["vmid"], r["throughput_bps"]) for r in rows], [(100, 200), (100, 300)])  # oldest first
        self.assertEqual(db.backup_paces(self.other, now - timedelta(days=60)), [])

    def test_pbs_names_one_query(self) -> None:
        pid = _pbs(self.cid, "pbs-a")
        self.assertEqual(
            db.pbs_connection_labels([pid, 999]), {pid: {"name": "pbs-a", "api_url": "https://pbs-a.example.de:8007"}}
        )
        self.assertEqual(db.pbs_connection_labels([]), {})


class ConductorSettingsDbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE conductor_cluster, conductor_node, conductor_datastore, conductor_namespace,"
                " conductor_route, conductor_pbs, vm_policies, vms, nodes, clusters RESTART IDENTITY CASCADE"
            )
            cur.execute(
                "INSERT INTO clusters (name, slug, api_url, enrollment_secret, created_at)"
                " VALUES ('pve-berlin', 'pve-berlin', 'https://pve-a.example.de:8006', 's', now()) RETURNING id"
            )
            self.cluster_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO nodes (cluster_id, name, status) VALUES (%s, 'node-a', 'online') RETURNING id",
                (self.cluster_id,),
            )
            self.node_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind)"
                " VALUES (%s, 'node-a', 100, 'vm-a', 'pbs') RETURNING id",
                (self.cluster_id,),
            )
            self.vm_id = cur.fetchone()["id"]
            conn.commit()

    def test_init_db_twice(self) -> None:
        db.init_db()

    def test_cluster_defaults_and_set(self) -> None:
        d = db.get_conductor_cluster(self.cluster_id)
        self.assertEqual(d["mode"], "off")
        # Nothing stored of its own: empty = inherit (the chain gives 4 / 18:30 / 07:00).
        self.assertEqual((d["weekly_day"], d["start_time"], d["night_end"]), (None, None, None))
        self.assertIsNone(d["default_storage"])
        db.set_conductor_cluster(self.cluster_id, mode="dry_run", default_storage="pbs-a")
        d = db.get_conductor_cluster(self.cluster_id)
        self.assertEqual((d["mode"], d["default_storage"]), ("dry_run", "pbs-a"))
        with self.assertRaises(ValueError):
            db.set_conductor_cluster(self.cluster_id, bogus=1)
        with self.assertRaises(Exception):
            db.set_conductor_cluster(self.cluster_id, mode="bogus")

    def test_node_fleecing(self) -> None:
        self.assertEqual(db.get_conductor_node_fleecing(self.cluster_id), {})
        db.set_conductor_node(self.node_id, "")
        self.assertEqual(db.get_conductor_node_fleecing(self.cluster_id), {"node-a": ""})
        db.set_conductor_node(self.node_id, None)
        self.assertEqual(db.get_conductor_node_fleecing(self.cluster_id), {"node-a": None})

    def test_guest_without_policy_row(self) -> None:
        self.assertEqual(db.list_guest_conductor(self.cluster_id), {})
        db.upsert_guest_conductor(self.vm_id, c_backup="storage", c_storage="pbs-a", c_retention={"keep-last": 3})
        row = db.list_guest_conductor(self.cluster_id)[100]
        self.assertEqual((row["c_backup"], row["c_storage"], row["c_cadence"]), ("storage", "pbs-a", "daily"))
        self.assertEqual(row["c_retention"], {"keep-last": 3})
        db.upsert_guest_conductor(self.vm_id, c_cadence="weekly")
        row = db.list_guest_conductor(self.cluster_id)[100]
        self.assertEqual((row["c_backup"], row["c_cadence"]), ("storage", "weekly"))
        with self.assertRaises(ValueError):
            db.upsert_guest_conductor(self.vm_id, owner_name="x")

    def test_datastore_namespace_pbs(self) -> None:
        self.assertEqual(db.get_conductor_datastore("pbs-a.example", "store-a")["mode"], "off")
        db.set_conductor_datastore("pbs-a.example", "store-a", mode="active", slow=True)
        d = db.get_conductor_datastore("pbs-a.example", "store-a")
        self.assertEqual((d["mode"], d["slow"], d["gc_interval_days"]), ("active", True, None))
        self.assertEqual(len(db.list_conductor_datastores()), 1)
        with self.assertRaises(ValueError):
            db.set_conductor_datastore("pbs-a.example", "store-a", nope=1)
        self.assertIsNone(db.get_conductor_namespace("pbs-a.example", "store-a", ""))
        db.set_conductor_namespace("pbs-a.example", "store-a", "", {"keep-daily": 5}, None)
        ns = db.get_conductor_namespace("pbs-a.example", "store-a", "")
        self.assertEqual((ns["retention_daily"], ns["retention_weekly"]), ({"keep-daily": 5}, None))
        self.assertIsNone(db.get_conductor_pbs("pbs-a.example")["pulls_per_direction"])
        db.set_conductor_pbs("pbs-a.example", pulls_per_direction=2)
        self.assertEqual(db.get_conductor_pbs("pbs-a.example")["pulls_per_direction"], 2)
        db.set_conductor_pbs("pbs-a.example", gc_interval_days=3, retention_daily={"keep-daily": 9})
        pbs = db.get_conductor_pbs("pbs-a.example")
        self.assertEqual((pbs["pulls_per_direction"], pbs["gc_interval_days"]), (2, 3))  # fields not named stay
        self.assertEqual((pbs["retention_daily"], pbs["retention_weekly"]), ({"keep-daily": 9}, None))
        db.set_conductor_pbs("pbs-a.example", pulls_per_direction=None)
        self.assertIsNone(db.get_conductor_pbs("pbs-a.example")["pulls_per_direction"])
        with self.assertRaises(ValueError):
            db.set_conductor_pbs("pbs-a.example", nope=1)

    def test_route_upsert_idempotent(self) -> None:
        fields = {
            "src_host": "pbs-a.example", "src_store": "store-a", "src_ns": "",
            "dst_host": "pbs-b.example", "dst_store": "store-b", "dst_ns": "",
        }  # fmt: skip
        first = db.upsert_conductor_route(
            **fields, remote_name="remote-b", windows=[{"from": [4, "18:00"], "to": [0, "07:00"]}]
        )
        second = db.upsert_conductor_route(**fields, rate_in="50M")
        self.assertEqual(first, second)
        routes = db.list_conductor_routes()
        self.assertEqual(len(routes), 1)
        self.assertEqual((routes[0]["remote_name"], routes[0]["rate_in"]), ("remote-b", "50M"))
        db.update_conductor_route(first, rate_in="")
        self.assertEqual(db.list_conductor_routes()[0]["rate_in"], "")
        with self.assertRaises(ValueError):
            db.update_conductor_route(first, id=5)


class PveStoragesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        db.create_cluster("B", "b", "https://pve-b.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("a")["id"]
        self.other = db.get_cluster_by_slug("b")["id"]

    @staticmethod
    def storage(name: str, **fields) -> dict:
        return {
            "storage_id": name, "type": "zfspool", "content": ["images"], "nodes": [], "shared": False,
            "disabled": False, **fields,
        }  # fmt: skip

    def test_round_trip_is_per_cluster_and_replaced_as_listed(self) -> None:
        db.replace_pve_storages(self.cid, [self.storage("local-zfs"), self.storage("nfs", nodes=["n1"], shared=True)])
        db.replace_pve_storages(self.other, [self.storage("elsewhere")])
        listed = db.list_pve_storages(self.cid)
        self.assertEqual([s["storage_id"] for s in listed], ["local-zfs", "nfs"])
        self.assertEqual(
            (listed[1]["type"], listed[1]["content"], listed[1]["nodes"], listed[1]["shared"], listed[1]["disabled"]),
            ("zfspool", ["images"], ["n1"], True, False),
        )
        db.replace_pve_storages(self.cid, [self.storage("only")])
        self.assertEqual([s["storage_id"] for s in db.list_pve_storages(self.cid)], ["only"])
        self.assertEqual([s["storage_id"] for s in db.list_pve_storages(self.other)], ["elsewhere"])

    def test_a_failed_read_keeps_the_rows(self) -> None:
        from app.web import sync

        db.replace_pve_storages(self.cid, [self.storage("local-zfs")])
        sync.record_pve_storages(db.get_cluster_by_slug("a"), None)  # None = the storage config could not be read
        self.assertEqual([s["storage_id"] for s in db.list_pve_storages(self.cid)], ["local-zfs"])
        sync.record_pve_storages(db.get_cluster_by_slug("a"), [self.storage("new")])
        self.assertEqual([s["storage_id"] for s in db.list_pve_storages(self.cid)], ["new"])
        # An empty list is an answer, too: no storages left.
        sync.record_pve_storages(db.get_cluster_by_slug("a"), [])
        self.assertEqual(db.list_pve_storages(self.cid), [])

    def test_the_rows_go_with_the_cluster(self) -> None:
        db.replace_pve_storages(self.cid, [self.storage("local-zfs")])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM clusters WHERE id = %s", (self.cid,))
            cur.execute("SELECT count(*) AS n FROM pve_storages WHERE cluster_id = %s", (self.cid,))
            self.assertEqual(cur.fetchone()["n"], 0)


_ROUTE = {
    "src_host": "pbs-a.example.de", "src_store": "store-a", "src_ns": "", "dst_host": "pbs-c.example.de",
    "dst_store": "store-c", "dst_ns": "", "remote_name": "r",
}  # fmt: skip


class AutoRoutesTestCase(unittest.TestCase):
    """The offsite routes the pull sync jobs give exist after every sync."""

    def setUp(self) -> None:
        from unittest import mock

        from app.services.conductor.prefill import Proposal

        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_route RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("A", "a", "https://pve-a.example.de:8006", "secret")
        self.cluster = db.get_cluster_by_slug("a")
        proposal = Proposal(None, {}, [_ROUTE, {**_ROUTE, "src_store": "store-b", "dst_ns": "x"}])
        patch = mock.patch("app.services.conductor.proposal_store.build", return_value=proposal)
        patch.start()
        self.addCleanup(patch.stop)

    def test_routes_derived_from_the_jobs_are_stored(self) -> None:
        from app.web import sync

        sync.record_conductor_routes(self.cluster)
        self.assertEqual([r["src_store"] for r in db.list_conductor_routes()], ["store-a", "store-b"])

    def test_an_edited_route_keeps_its_windows_and_rate(self) -> None:
        from app.web import sync

        sync.record_conductor_routes(self.cluster)
        first = db.list_conductor_routes()[0]
        windows = [{"from": [1, "20:00"], "to": [2, "06:00"]}]
        db.update_conductor_route(first["id"], windows=windows, rate_in="20MiB", cycle_start=[5, "19:00"])
        sync.record_conductor_routes(self.cluster)
        routes = db.list_conductor_routes()
        self.assertEqual(len(routes), 2)
        self.assertEqual((routes[0]["id"], routes[0]["windows"], routes[0]["rate_in"]), (first["id"], windows, "20MiB"))
        self.assertEqual(routes[0]["cycle_start"], [5, "19:00"])

    def test_a_failure_is_logged_and_the_sync_step_carries_on(self) -> None:
        from unittest import mock

        from app.web import sync

        with (
            mock.patch("app.services.conductor.proposal_store.store_routes", side_effect=RuntimeError("boom")),
            mock.patch.object(sync.topology_store, "refresh_all") as refresh,
            self.assertLogs("app.web.sync", level="WARNING") as logged,
        ):
            sync.refresh_topology(self.cluster)  # the step the sync runs: must not raise
        refresh.assert_called_once()
        self.assertIn("boom", "".join(logged.output))

    def test_the_sync_step_stores_the_routes_after_the_diagrams_are_rebuilt(self) -> None:
        from unittest import mock

        from app.web import sync

        order: list[str] = []
        with (
            mock.patch.object(sync.topology_store, "refresh_all", side_effect=lambda: order.append("topology")),
            mock.patch(
                "app.services.conductor.proposal_store.store_routes", side_effect=lambda cid: order.append("routes")
            ),
        ):
            sync.refresh_topology(self.cluster)
        self.assertEqual(order, ["topology", "routes"])

    def test_the_sync_runs_that_step_in_its_topology_stage(self) -> None:
        # The stage of sync_cluster_backups calls the helper (the helper itself is tested above).
        import inspect

        from app.web import sync

        self.assertIn("refresh_topology(cluster)", inspect.getsource(sync.sync_cluster_backups))


class ConductorOwnStateTestCase(unittest.TestCase):
    """Own tasks, switches and takeover (migration 25)."""

    T0 = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)

    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE conductor_tasks, conductor_switches, conductor_takeover, conductor_datastore RESTART IDENTITY"
            )
            conn.commit()

    def test_own_task_roundtrip(self) -> None:
        task_id = db.record_own_task(
            pbs_host="pbs-frankfurt.example.com",
            store="store-a",
            kind="prune",
            upid="UPID:pbs:1",
            started_at=self.T0,
            keep={"keep-last": 3},
        )
        (open_task,) = db.open_own_tasks()
        self.assertEqual(open_task["id"], task_id)
        self.assertEqual(open_task["keep"], {"keep-last": 3})
        self.assertEqual((open_task["ns"], open_task["grp"], open_task["detail"]), ("", "", ""))
        self.assertIsNone(open_task["ok"])
        end = self.T0 + timedelta(minutes=5)
        db.finish_own_task(task_id, ended_at=end, ok=True, detail="done")
        self.assertEqual(db.open_own_tasks(), [])
        (listed,) = db.list_own_tasks(self.T0 - timedelta(hours=1))
        self.assertEqual((listed["ok"], listed["ended_at"], listed["detail"]), (True, end, "done"))
        self.assertEqual(db.list_own_tasks(self.T0 + timedelta(hours=1)), [])
        self.assertEqual(db.own_upids(self.T0 - timedelta(hours=1)), {"UPID:pbs:1"})

    def test_own_upid_is_unique(self) -> None:
        kwargs = {"pbs_host": "pbs-frankfurt.example.com", "store": "store-a", "kind": "gc", "started_at": self.T0}
        db.record_own_task(upid="UPID:pbs:2", **kwargs)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            db.record_own_task(upid="UPID:pbs:2", **kwargs)
        # a synchronous task has no UPID: any number of them is fine, and none is listed as a UPID
        db.record_own_task(**kwargs)
        db.record_own_task(**kwargs)
        self.assertEqual(db.own_upids(self.T0 - timedelta(hours=1)), {"UPID:pbs:2"})

    def test_switch_set_replace_clear(self) -> None:
        until = self.T0 + timedelta(hours=2)
        db.set_switch("global", "", "pause", until, "admin")
        db.set_switch("pbs", "pbs-frankfurt.example.com", "maintenance", None, "admin")
        db.set_switch("global", "", "stop", None, "other")
        rows = {(r["scope"], r["key"]): r for r in db.list_switches()}
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows["global", ""]["state"], rows["global", ""]["set_by"]), ("stop", "other"))
        self.assertIsNone(rows["global", ""]["until"])
        self.assertIsNotNone(rows["global", ""]["set_at"])
        db.clear_switch("global", "")
        db.clear_switch("global", "")  # clearing nothing is fine
        self.assertEqual([(r["scope"], r["key"]) for r in db.list_switches()], [("pbs", "pbs-frankfurt.example.com")])

    def test_takeover_open_only_hides_restored(self) -> None:
        host = "pbs-frankfurt.example.com"
        first = db.remember_takeover(
            host, "store-a", "prune_job", "job1", {"schedule": "daily", "keep-last": 3}, self.T0
        )
        db.remember_takeover(host, "store-a", "gc_schedule", "", {"gc-schedule": "sat 03:00"}, self.T0)
        db.remember_takeover(host, "store-b", "prune_job", "job9", {}, self.T0)
        self.assertEqual(len(db.list_takeover(host, "store-a")), 2)
        db.mark_restored(first, self.T0 + timedelta(hours=1))
        (still,) = db.list_takeover(host, "store-a")
        self.assertEqual(still["kind"], "gc_schedule")
        self.assertEqual(still["original"], {"gc-schedule": "sat 03:00"})
        both = db.list_takeover(host, "store-a", open_only=False)
        self.assertEqual(len(both), 2)
        self.assertEqual(next(r for r in both if r["id"] == first)["original"]["keep-last"], 3)

    def test_conductor_active(self) -> None:
        self.assertFalse(db.conductor_active())
        db.set_conductor_datastore("pbs-frankfurt.example.com", "store-a", mode="dry_run")
        self.assertFalse(db.conductor_active())
        db.set_conductor_datastore("pbs-frankfurt.example.com", "store-a", mode="active")
        self.assertTrue(db.conductor_active())

    def test_migration_26_adds_the_connection_of_an_own_task(self) -> None:
        from app import db_migrations

        self.addCleanup(db_migrations.run_migrations)
        db.record_own_task(pbs_host="h", store="s", kind="gc", upid="UPID:h:1", started_at=self.T0)
        with db.connect() as conn, conn.cursor() as cur:  # the v3.40 schema
            cur.execute("ALTER TABLE conductor_tasks DROP COLUMN pbs_connection_id")
            cur.execute("DELETE FROM schema_migrations WHERE version = 26")
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [26])
        (statements,) = [s for v, _d, s in db_migrations.MIGRATIONS if v == 26]
        with db.connect() as conn, conn.cursor() as cur:  # idempotent
            for statement in statements:
                cur.execute(statement)
            conn.commit()
        (kept,) = db.open_own_tasks()
        self.assertEqual((kept["upid"], kept["pbs_connection_id"]), ("UPID:h:1", None))
        task_id = db.record_own_task(pbs_host="h", store="s", kind="gc", upid="UPID:h:2", started_at=self.T0,
                                     pbs_connection_id=7)  # fmt: skip
        self.assertEqual([t["pbs_connection_id"] for t in db.open_own_tasks() if t["id"] == task_id], [7])

    def test_own_upids_include_open_tasks_older_than_since(self) -> None:
        old = self.T0 - timedelta(days=40)
        db.record_own_task(pbs_host="h", store="s", kind="verify", upid="UPID:h:open", started_at=old)
        done = db.record_own_task(pbs_host="h", store="s", kind="verify", upid="UPID:h:done", started_at=old)
        db.finish_own_task(done, ended_at=old, ok=True)
        self.assertEqual(db.own_upids(self.T0 - timedelta(days=1)), {"UPID:h:open"})
        self.assertEqual({r["upid"] for r in db.list_own_tasks(self.T0 - timedelta(days=1))}, {"UPID:h:open"})

    def test_note_and_adopt_own_task(self) -> None:
        task_id = db.record_own_task(pbs_host="h", store="s", kind="gc", started_at=self.T0, detail="outcome unknown")
        db.adopt_own_task(task_id, "UPID:h:9")
        db.note_own_task(task_id, "aborted on stop")
        (row,) = db.open_own_tasks()
        self.assertEqual((row["upid"], row["detail"], row["ended_at"]), ("UPID:h:9", "aborted on stop", None))

    def test_migration_25_is_idempotent(self) -> None:
        from app import db_migrations

        self.addCleanup(db_migrations.run_migrations)
        db.set_conductor_datastore("pbs-frankfurt.example.com", "store-a", mode="dry_run", slow=True)
        db.insert_conductor_decisions(
            [
                {
                    "decided_at": self.T0,
                    "pbs_host": "pbs-frankfurt.example.com",
                    "store": "store-a",
                    "ns": "",
                    "grp": "",
                    "node": "",
                    "kind": "gc",
                    "reason": "",
                    "virtual_start": self.T0,
                    "virtual_end": self.T0,
                    "mode": "dry_run",
                    "upid": "",
                    "ended": False,
                    "src_host": "",
                    "src_store": "",
                }
            ]
        )
        with db.connect() as conn, conn.cursor() as cur:  # the v3.39 schema: none of the new objects
            cur.execute("DROP TABLE conductor_tasks, conductor_switches, conductor_takeover")
            cur.execute("ALTER TABLE conductor_datastore DROP COLUMN active_since")
            cur.execute("ALTER TABLE conductor_decisions DROP COLUMN task_id")
            # Every migration that adds to the dropped tables runs again - the later ones too, or the tests after
            # this one work on tables without their newer columns (seen in a run of all tests on one database).
            dropped = ("conductor_tasks", "conductor_switches", "conductor_takeover")
            again = sorted(v for v, _d, st in db_migrations.MIGRATIONS if any(t in s for s in st for t in dropped))
            cur.execute("DELETE FROM schema_migrations WHERE version = ANY(%s)", (again,))
            conn.commit()
        before = (db.list_conductor_datastores(), db.list_conductor_decisions(self.T0))
        self.assertEqual(again[:6], [25, 26, 28, 30, 31, 32])  # 26.. add to tables 25 creates
        self.assertEqual(db_migrations.run_migrations(), again)
        (statements,) = [s for v, _d, s in db_migrations.MIGRATIONS if v == 25]
        with db.connect() as conn, conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [])
        after = (db.list_conductor_datastores(), db.list_conductor_decisions(self.T0))
        strip = lambda rows: [{k: v for k, v in r.items() if k not in ("active_since", "task_id")} for r in rows]  # noqa: E731
        self.assertEqual((strip(after[0]), strip(after[1])), (strip(before[0]), strip(before[1])))
        db.record_own_task(pbs_host="h", store="s", kind="gc", started_at=self.T0)  # the tables work again
        db.remember_pve_retention(1, "storage", "pbs-a", "keep-last=3", "a", self.T0)  # migration 30 again too

    def test_rows_in_the_new_tables_survive_a_rerun_of_the_migrations(self) -> None:
        from app import db_migrations

        self.addCleanup(db_migrations.run_migrations)
        task_id = db.record_own_task(pbs_host="h", store="s", kind="protect", upid="UPID:h:keep", started_at=self.T0)
        db.set_switch("global", "", "pause", self.T0 + timedelta(hours=1), "alice@example.com")
        db.remember_takeover("h", "s", "prune_job", "daily-prune", {"schedule": "0:30"}, self.T0)
        db.remember_pve_retention(1, "storage", "pbs-a", "keep-last=3", "a", self.T0)
        before = (db.open_own_tasks(), db.list_switches(), db.list_open_takeovers())
        with db.connect() as conn, conn.cursor() as cur:
            for version in (25, 26, 28, 30, 31, 32):
                (statements,) = [s for v, _d, s in db_migrations.MIGRATIONS if v == version]
                for statement in statements:
                    cur.execute(statement)
            cur.execute("DELETE FROM schema_migrations WHERE version IN (25, 26, 28, 30, 31, 32)")
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [25, 26, 28, 30, 31, 32])
        self.assertEqual((db.open_own_tasks(), db.list_switches(), db.list_open_takeovers()), before)
        self.assertEqual([t["id"] for t in db.open_own_tasks()], [task_id])

    def test_migration_31_indexes_the_own_tasks_by_datastore_and_start(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'conductor_tasks'")
            defs = [row["indexdef"] for row in cur.fetchall()]
        self.assertTrue(any("(pbs_host, store, started_at)" in d for d in defs), defs)
