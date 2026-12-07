"""The Run timeline attributes a PBS task to a guest of THIS cluster only by hard evidence (the namespace the
cluster's PVE storages write into, or its own PVE backup run at that time), never by the bare vmid: two
clusters sharing a datastore each have their own vm/100."""

import json
import os
import unittest
from datetime import UTC, datetime, timedelta

from app.services.conductor import dryrun
from app.services.conductor.model import Action

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
HOST = "pbs-a.example.de"
A, B, SHARED = (HOST, "store-a", "a"), (HOST, "store-a", "b"), (HOST, "store-a", "")


class OwnsGroupTests(unittest.TestCase):
    def test_a_namespace_only_this_cluster_writes_into_is_evidence(self) -> None:
        self.assertTrue(dryrun.owns_group(A, "vm/100", "backup", NOW, ({A}, {B}), []))
        self.assertTrue(dryrun.owns_group(A, "vm/100", "verify", NOW, ({A}, {B}), []))

    def test_another_clusters_namespace_is_not_this_clusters_guest(self) -> None:
        self.assertFalse(dryrun.owns_group(B, "vm/100", "backup", NOW, ({A}, {B}), [("vm/100", NOW)]))

    def test_a_shared_namespace_needs_this_clusters_pve_run_of_the_group(self) -> None:
        places = ({SHARED}, {SHARED})
        self.assertTrue(
            dryrun.owns_group(SHARED, "vm/100", "backup", NOW, places, [("vm/100", NOW - timedelta(seconds=40))])
        )
        self.assertFalse(
            dryrun.owns_group(SHARED, "vm/100", "backup", NOW, places, [("vm/100", NOW - timedelta(minutes=9))])
        )
        self.assertFalse(dryrun.owns_group(SHARED, "vm/100", "backup", NOW, places, [("vm/101", NOW)]))
        # no PVE run for a verify: no guest name rather than a wrong one
        self.assertFalse(dryrun.owns_group(SHARED, "vm/100", "verify", NOW, places, [("vm/100", NOW)]))

    def test_no_group_or_no_place_known(self) -> None:
        self.assertFalse(dryrun.owns_group(A, "", "gc", NOW, ({A}, set()), []))
        self.assertFalse(dryrun.owns_group(A, "vm/100", "backup", NOW, (set(), set()), [("vm/100", NOW)]))


if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db


def setUpModule() -> None:
    db.init_db()


class SharedDatastoreTimelineTests(unittest.TestCase):
    """Two clusters, one PBS datastore, each with its own vm/100 (different names)."""

    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_decisions, pbs_task_history RESTART IDENTITY CASCADE")
            conn.commit()
        self.cids = []
        for slug, name in (("pve-one", "app-one"), ("pve-two", "db-two")):
            db.create_cluster(slug, slug, f"https://{slug}.example.de:8006", "secret")
            cid = db.get_cluster_by_slug(slug)["id"]
            self.cids.append(cid)
            db.sync_cluster_inventory(
                cid,
                [{"name": "pve1", "status": "online"}],
                [{"node_name": "pve1", "vmid": 100, "name": name, "backup_kind": "daily", "last_backup_at": None}],
            )
        db.upsert_pbs_connection(
            self.cids[0],
            {"name": "pbs-a", "api_url": f"https://{HOST}:8007", "api_token_id": "t", "api_token_secret": "s"},
        )
        self.pbs_id = db.list_pbs_connections(self.cids[0])[0]["id"]
        topology = {"columns": [[{"conn_id": self.pbs_id, "stores": [{"id": "ds1", "store": "store-a"}]}]], "edges": []}
        for cid in self.cids:
            db.save_cluster_topology(cid, json.dumps(topology))

    def tearDown(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_decisions, pbs_task_history RESTART IDENTITY CASCADE")
            conn.commit()

    def targets(self, ns_one: str, ns_two: str) -> None:
        for cid, ns in zip(self.cids, (ns_one, ns_two), strict=True):
            db.replace_pve_pbs_targets(
                cid,
                [{"storage_id": "pbs", "server": HOST, "fingerprint": "", "datastore": "store-a", "namespace": ns,
                  "pbs_id": self.pbs_id}],
            )  # fmt: skip

    def writer(self, upid: str, ns: str, started: datetime) -> None:
        db.upsert_pbs_tasks(
            self.pbs_id,
            [{"upid": upid, "kind": "backup", "store": "store-a", "ns": ns, "group": "vm/100",
              "started": started, "ended": started + timedelta(minutes=10), "ok": True}],
        )  # fmt: skip

    def pve_run(self, cid: int, started: datetime) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_events (vm_id, started_at, finished_at, status, source)"
                " SELECT id, %s, %s, 'ok', 'pbs' FROM vms WHERE vmid = 100 AND cluster_id = %s",
                (started, started + timedelta(minutes=10), cid),
            )
            conn.commit()

    def ds_backups(self, cid: int) -> list[tuple]:
        data = dryrun.timeline(cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        return sorted(
            (r["start"], r["guest"], r["cluster_guest"])
            for r in data["real"]
            if r["lane"].startswith("ds:") and r["kind"] == "backup"
        )

    def test_own_namespaces_each_cluster_names_only_its_own_run(self) -> None:
        self.targets("a", "b")
        one, two = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
        self.writer("UPID:one", "a", one)
        self.writer("UPID:two", "b", two)
        # the other cluster's run carries ITS guest's name (by its namespace), never counted as this cluster's
        self.assertEqual(self.ds_backups(self.cids[0]), [(one, "app-one", True), (two, "db-two", False)])
        self.assertEqual(self.ds_backups(self.cids[1]), [(one, "app-one", False), (two, "db-two", True)])
        data = dryrun.timeline(self.cids[0], NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        whose = {r["guest"]: r["guest_cluster"] for r in data["real"] if r["lane"].startswith("ds:")}
        self.assertEqual(whose, {"app-one": None, "db-two": "pve-two"})

    def test_shared_namespace_attributed_by_the_clusters_own_pve_run(self) -> None:
        self.targets("", "")
        one, two = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
        self.writer("UPID:one", "", one)
        self.writer("UPID:two", "", two)
        self.pve_run(self.cids[0], one - timedelta(seconds=20))
        self.pve_run(self.cids[1], two - timedelta(seconds=20))
        self.assertEqual(self.ds_backups(self.cids[0]), [(one, "app-one", True), (two, None, False)])
        self.assertEqual(self.ds_backups(self.cids[1]), [(one, None, False), (two, "db-two", True)])

    def own_verify(self, ns: str, started: datetime) -> None:
        db.record_own_task(pbs_host=HOST, store="store-a", ns=ns, grp="vm/100", kind="verify",
                           upid=f"UPID:pbs:{ns or 'root'}:verify", started_at=started,
                           ended_at=started + timedelta(minutes=30), ok=True)  # fmt: skip

    def own_verifies(self, cid: int) -> list[tuple]:
        data = dryrun.timeline(cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        return sorted((r["start"], r["guest"], r["ns"]) for r in data["real"] if r["kind"] == "verify")

    def clear_own_tasks(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_tasks RESTART IDENTITY CASCADE")
            conn.commit()

    def test_an_own_backup_into_a_namespace_is_drawn_once(self) -> None:
        # PBS names no namespace in a backup task's id: its history row of Backup Sentinel's own backup has ns ""
        self.clear_own_tasks()
        self.addCleanup(self.clear_own_tasks)
        self.targets("a", "b")
        start = NOW - timedelta(hours=3)
        task = db.record_own_backup(cluster_id=self.cids[0], node="pve1", vmid=100, pbs_host=HOST, store="store-a",
                                    ns="a", grp="vm/100", upid="UPID:pve1:own", started_at=start)  # fmt: skip
        db.finish_own_task(task, ended_at=start + timedelta(minutes=10), ok=True, detail="")
        self.writer("UPID:pbs:writer", "", start + timedelta(seconds=20))
        data = dryrun.timeline(self.cids[0], NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        backups = [(r["lane"], r["guest"], bool(r.get("ours"))) for r in data["real"] if r["kind"] == "backup"]
        self.assertEqual(backups, [(f"ds:{HOST}/store-a", "app-one", True)])

    def test_an_own_verify_is_named_with_the_same_evidence_as_a_pbs_task(self) -> None:
        self.clear_own_tasks()
        self.addCleanup(self.clear_own_tasks)  # recent own tasks would offer the Run tab elsewhere
        self.targets("a", "b")
        one, two = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
        self.own_verify("a", one)
        self.own_verify("b", two)
        # each cluster names only the verify of its own vm/100; the namespace travels with the bar
        # and the verify of the other cluster's vm/100 carries that guest's name (its namespace is the evidence)
        self.assertEqual(self.own_verifies(self.cids[0]), [(one, "app-one", "a"), (two, "db-two", "b")])
        self.assertEqual(self.own_verifies(self.cids[1]), [(one, "app-one", "a"), (two, "db-two", "b")])
        # ... and only its own is a row of its table: the other's stays an outline in the timeline
        for cid, ns in zip(self.cids, ("a", "b"), strict=True):
            data = dryrun.timeline(cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
            self.assertEqual({r["ns"]: r["anothers"] for r in data["real"] if r["kind"] == "verify"},
                             {"a": ns != "a", "b": ns != "b"})  # fmt: skip
        # a pull into the other cluster's namespace is the other cluster's too (seen live: most such rows)
        db.record_own_task(pbs_host=HOST, store="store-a", ns="b", grp="vm/100", kind="sync", upid="UPID:pbs:pull",
                           started_at=two, ended_at=two + timedelta(minutes=5), ok=True)  # fmt: skip
        for cid, foreign in zip(self.cids, (True, False), strict=True):
            data = dryrun.timeline(cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
            self.assertEqual([r["anothers"] for r in data["real"] if r["kind"] == "sync"], [foreign])
        self.targets("", "")
        self.assertEqual(self.own_verifies(self.cids[0]), [(one, None, "a"), (two, None, "b")])  # no evidence

    def test_a_running_own_task_carries_the_end_its_decision_expects(self) -> None:
        self.clear_own_tasks()
        self.addCleanup(self.clear_own_tasks)
        self.targets("a", "b")
        start = NOW - timedelta(hours=1)
        db.record_own_task(pbs_host=HOST, store="store-a", ns="a", grp="vm/100", kind="verify",
                           upid="UPID:pbs:running:verify", started_at=start)  # fmt: skip
        self.own_verify("b", NOW - timedelta(hours=3))  # finished: no estimate
        row = dryrun.decision_row(
            Action("start_verify", ds=(HOST, "store-a"), ns="a", group="vm/100", reason="verify_due",
                   upid="UPID:pbs:running:verify"), start, 4 * 3600, mode="active")  # fmt: skip
        db.insert_conductor_decisions([row])
        data = dryrun.timeline(self.cids[0], NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        ends = {r["ns"]: r["expected_end"] for r in data["real"] if r["kind"] == "verify"}
        self.assertEqual(ends, {"a": start + timedelta(hours=4), "b": None})

    def test_a_datastores_decision_about_another_clusters_namespace_is_not_listed(self) -> None:
        """Seen live 2026-12-06: a cluster's Run tab listed the prunes of another cluster's namespace on a
        shared datastore as if they were its own."""
        self.targets("a", "b")
        at = NOW - timedelta(hours=1)
        rows = [
            dryrun.decision_row(Action("prune", ds=(HOST, "store-a"), ns=ns, group="vm/100", reason="retention"),
                                at, 0, mode="active")
            for ns in ("a", "b", "old")
        ]  # fmt: skip
        rows.append(dryrun.decision_row(Action("start_gc", ds=(HOST, "store-a"), reason="gc_due"), at, 3600,
                                        mode="active"))  # fmt: skip
        db.insert_conductor_decisions(rows)

        def listed(cid: int) -> list[tuple]:
            data = dryrun.timeline(cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
            return sorted((d["kind"], d["ns"] or "") for d in data["active_decisions"])

        # its own namespace, a namespace no cluster writes into, and the datastore's GC - not the other's
        self.assertEqual(listed(self.cids[0]), [("gc", ""), ("prune", "a"), ("prune", "old")])
        self.assertEqual(listed(self.cids[1]), [("gc", ""), ("prune", "b"), ("prune", "old")])

    def test_shared_namespace_without_a_pve_run_shows_no_name(self) -> None:
        self.targets("", "")
        self.writer("UPID:one", "", NOW - timedelta(hours=3))
        self.assertEqual(self.ds_backups(self.cids[0]), [(NOW - timedelta(hours=3), None, False)])
        self.assertEqual(self.ds_backups(self.cids[1]), [(NOW - timedelta(hours=3), None, False)])


if __name__ == "__main__":
    unittest.main()
