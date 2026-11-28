import unittest
from datetime import UTC, datetime

from app.services.conductor.prefill import propose
from app.services.pbs_topology import build_topology

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)
HOSTS = {1: "pbs-a.example.test", 2: "pbs-b.example.test"}
CONNS = [
    {"id": 1, "cluster_id": 10, "name": "pbs-a", "api_url": "https://pbs-a.example.test:8007", "fingerprint": "AA"},
    {"id": 2, "cluster_id": 10, "name": "pbs-b", "api_url": "https://pbs-b.example.test:8007", "fingerprint": "BB"},
]


def vm(vmid, guest_type="qemu", is_template=False):
    return {"vmid": vmid, "guest_type": guest_type, "is_template": is_template}


def pve_job(job_id, storage, vmids, schedule="*-*-* 21:00", enabled=True):
    return {
        "kind": "backup",
        "job_id": job_id,
        "storage": storage,
        "schedule": schedule,
        "enabled": enabled,
        "vmids": vmids,
    }


def target(storage_id, pbs_id=1, datastore="store-a", namespace=""):
    return {
        "storage_id": storage_id,
        "server": HOSTS[pbs_id],
        "datastore": datastore,
        "namespace": namespace,
        "pbs_id": pbs_id,
    }


def sync_job(job_id="s1", owner=2, store="store-b", ns="", enabled=True, **raw):
    raw = {"remote": "pbs-a", "remote-store": "store-a", **raw}
    return {
        "owner_kind": "pbs",
        "owner_id": owner,
        "kind": "sync",
        "job_id": job_id,
        "store": store,
        "ns": ns,
        "schedule": "daily",
        "enabled": enabled,
        "raw": raw,
    }


def prune_job(job_id="p1", owner=1, store="store-a", ns="", enabled=True, **keep):
    return {
        "owner_kind": "pbs",
        "owner_id": owner,
        "kind": "prune",
        "job_id": job_id,
        "store": store,
        "ns": ns,
        "schedule": "daily",
        "enabled": enabled,
        "raw": keep,
    }


def topology_for(targets, sync_rows):
    jobs = [
        {
            "pbs_id": row["owner_id"],
            "job_id": row["job_id"],
            "direction": row["raw"].get("sync-direction", "pull"),
            "store": row["store"],
            "ns": row["ns"],
            "remote_name": row["raw"].get("remote", ""),
            "remote_host": "",
            "remote_fingerprint": "",
            "remote_store": row["raw"].get("remote-store", ""),
            "remote_ns": row["raw"].get("remote-ns", ""),
            "schedule": row["schedule"],
            "last_run_state": "OK",
            "last_run_at": NOW,
            "next_run_at": None,
            "remote_pbs_id": 1,
        }
        for row in sync_rows
    ]
    return build_topology(10, targets, CONNS, jobs, [], now=NOW)


class GuestTests(unittest.TestCase):
    def test_daily_job_gives_storage_and_cadence(self) -> None:
        result = propose([vm(100)], [pve_job("j", "st-a", [100])], [], [target("st-a")], {})
        self.assertEqual(result.guests[100], {"storage": "st-a", "cadence": "daily", "route": None, "conflict": []})
        self.assertEqual(result.cluster_default_storage, "st-a")

    def test_only_weekly_jobs_make_it_weekly(self) -> None:
        result = propose([vm(100)], [pve_job("j", "st-a", [100], schedule="sun 03:00")], [], [], {})
        self.assertEqual(result.guests[100]["cadence"], "weekly")

    def test_daily_and_weekly_job_same_storage_is_daily(self) -> None:
        jobs = [pve_job("w", "st-a", [100], schedule="sun 03:00"), pve_job("d", "st-a", [100])]
        result = propose([vm(100)], jobs, [], [], {})
        self.assertEqual((result.guests[100]["cadence"], result.guests[100]["conflict"]), ("daily", []))

    def test_two_storages_one_daily_wins_and_conflicts_listed(self) -> None:
        jobs = [pve_job("d", "st-a", [100]), pve_job("w", "st-b", [100], schedule="sun 03:00")]
        guest = propose([vm(100)], jobs, [], [], {}).guests[100]
        self.assertEqual((guest["storage"], guest["cadence"], guest["conflict"]), ("st-a", "daily", ["st-a", "st-b"]))

    def test_two_daily_storages_no_choice(self) -> None:
        jobs = [pve_job("d1", "st-a", [100]), pve_job("d2", "st-b", [100])]
        result = propose([vm(100)], jobs, [], [], {})
        guest = result.guests[100]
        self.assertEqual((guest["storage"], guest["conflict"]), (None, ["st-a", "st-b"]))
        self.assertIsNone(result.cluster_default_storage)

    def test_guest_without_job_is_absent(self) -> None:
        result = propose([vm(100), vm(101)], [pve_job("j", "st-a", [100])], [], [], {})
        self.assertEqual(list(result.guests), [100])

    def test_disabled_job_ignored(self) -> None:
        result = propose([vm(100)], [pve_job("j", "st-a", [100], enabled=False)], [], [], {})
        self.assertEqual(result.guests, {})
        self.assertIsNone(result.cluster_default_storage)

    def test_job_naming_deleted_guest_ignored(self) -> None:
        result = propose([vm(100)], [pve_job("j", "st-a", [100, 999])], [], [], {})
        self.assertEqual(list(result.guests), [100])

    def test_template_proposed_when_a_job_covers_it_but_not_counted_for_default(self) -> None:
        jobs = [pve_job("j1", "st-a", [100]), pve_job("j2", "st-b", [200, 201])]
        result = propose([vm(100), vm(200, is_template=True), vm(201, is_template=True)], jobs, [], [], {})
        self.assertEqual(result.guests[200]["storage"], "st-b")
        self.assertEqual(result.cluster_default_storage, "st-a")

    def test_default_storage_most_guests_tie_alphabetical(self) -> None:
        jobs = [pve_job("j1", "st-b", [100, 101]), pve_job("j2", "st-a", [102, 103]), pve_job("j3", "st-c", [104])]
        result = propose([vm(i) for i in range(100, 105)], jobs, [], [], {})
        self.assertEqual(result.cluster_default_storage, "st-a")

    def test_conflicted_guest_not_counted_for_default(self) -> None:
        jobs = [
            pve_job("d", "st-a", [100]),
            pve_job("w", "st-b", [100], schedule="sun 03:00"),
            pve_job("e", "st-b", [101]),
        ]
        result = propose([vm(100), vm(101)], jobs, [], [], {})
        self.assertEqual(result.guests[100]["storage"], "st-a")
        self.assertEqual(result.cluster_default_storage, "st-b")

    def test_odd_input_never_raises(self) -> None:
        odd_jobs = [
            {"kind": "backup", "job_id": "x"},
            {"kind": "backup", "storage": "st-a", "vmids": None, "schedule": None, "enabled": None},
            pve_job("j", "", [100]),
            pve_job("k", "st-a", [100], schedule=""),
            pve_job("n", "st-a", 100),
            None,
        ]
        odd_pbs = [
            {"kind": "sync", "owner_id": 2},
            {"kind": "sync", "owner_id": 2, "store": "s", "raw": None},
            {"kind": "prune", "owner_id": 1, "store": "s", "raw": {"keep-daily": "x"}},
            {"kind": "prune", "owner_id": 1, "store": "s"},
            {},
        ]
        result = propose([vm(100), {"vmid": 101}], odd_jobs, odd_pbs, [{}], None, pbs_hosts=None)
        self.assertEqual(result.guests[100]["storage"], "st-a")
        self.assertEqual((result.routes, result.namespaces), ([], []))


class RouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.targets = [target("st-a")]
        self.vms = [vm(100), vm(101), vm(102, "lxc")]
        self.jobs = [pve_job("j", "st-a", [100, 101, 102])]

    def run_propose(self, sync_rows, targets=None, vms=None, hosts=HOSTS):
        targets = self.targets if targets is None else targets
        return propose(
            self.vms if vms is None else vms,
            self.jobs,
            sync_rows,
            targets,
            topology_for(targets, sync_rows),
            pbs_hosts=hosts,
        )

    def test_pull_job_from_cluster_target_becomes_route(self) -> None:
        result = self.run_propose([sync_job()])
        self.assertEqual(
            result.routes,
            [
                {
                    "src_host": "pbs-a.example.test",
                    "src_store": "store-a",
                    "src_ns": "",
                    "dst_host": "pbs-b.example.test",
                    "dst_store": "store-b",
                    "dst_ns": "",
                    "remote_name": "pbs-a",
                }
            ],
        )
        self.assertEqual([result.guests[v]["route"] for v in (100, 101, 102)], [0, 0, 0])

    def test_exclude_filter_respected(self) -> None:
        result = self.run_propose([sync_job(**{"group-filter": ["exclude:group:vm/101"]})])
        self.assertEqual([result.guests[v]["route"] for v in (100, 101, 102)], [0, None, 0])

    def test_include_group_filter(self) -> None:
        result = self.run_propose([sync_job(**{"group-filter": ["group:vm/100", "include:group:ct/102"]})])
        self.assertEqual([result.guests[v]["route"] for v in (100, 101, 102)], [0, None, 0])

    def test_type_filter(self) -> None:
        result = self.run_propose([sync_job(**{"group-filter": ["type:ct"]})])
        self.assertEqual([result.guests[v]["route"] for v in (100, 101, 102)], [None, None, 0])

    def test_regex_filter_and_exclude_combined(self) -> None:
        result = self.run_propose([sync_job(**{"group-filter": ["regex:^vm/10[01]$", "exclude:regex:101"]})])
        self.assertEqual([result.guests[v]["route"] for v in (100, 101, 102)], [0, None, None])

    def test_single_string_filter_and_bad_regex_do_not_raise(self) -> None:
        result = self.run_propose([sync_job(**{"group-filter": "regex:["})])
        self.assertEqual([result.guests[v]["route"] for v in (100, 101, 102)], [None, None, None])

    def test_push_job_ignored(self) -> None:
        self.assertEqual(self.run_propose([sync_job(**{"sync-direction": "push"})]).routes, [])

    def test_disabled_sync_job_ignored(self) -> None:
        self.assertEqual(self.run_propose([sync_job(enabled=False)]).routes, [])

    def test_source_not_a_cluster_target_gives_no_route(self) -> None:
        result = self.run_propose([sync_job(**{"remote-store": "store-other"})])
        self.assertEqual(result.routes, [])
        self.assertIsNone(result.guests[100]["route"])

    def test_guest_on_other_datastore_not_routed(self) -> None:
        targets = [target("st-a"), target("st-x", datastore="store-x")]
        self.jobs = [pve_job("j", "st-a", [100]), pve_job("k", "st-x", [101])]
        result = self.run_propose([sync_job()], targets=targets)
        self.assertEqual((result.guests[100]["route"], result.guests[101]["route"]), (0, None))

    def test_namespaces_map_source_and_destination(self) -> None:
        targets = [target("st-a", namespace="site")]
        result = self.run_propose([sync_job(ns="site", **{"remote-ns": "site"})], targets=targets)
        self.assertEqual((result.routes[0]["src_ns"], result.routes[0]["dst_ns"]), ("site", "site"))
        self.assertEqual(result.guests[100]["route"], 0)

    def test_without_host_mapping_no_route_and_no_error(self) -> None:
        self.assertEqual(self.run_propose([sync_job()], hosts={}).routes, [])

    def test_missing_topology_no_route(self) -> None:
        result = propose(self.vms, self.jobs, [sync_job()], self.targets, {}, pbs_hosts=HOSTS)
        self.assertEqual(result.routes, [])


class NamespaceTests(unittest.TestCase):
    def test_enabled_prune_job_gives_retention(self) -> None:
        job = prune_job(**{"keep-daily": 30, "keep-monthly": "6", "keep-last": 0, "max-depth": 1})
        result = propose([], [], [job], [], {})
        self.assertEqual(
            result.namespaces,
            [{"pbs_id": 1, "store": "store-a", "ns": "", "retention": {"keep-daily": 30, "keep-monthly": 6}}],
        )

    def test_disabled_prune_job_ignored(self) -> None:
        self.assertEqual(propose([], [], [prune_job(enabled=False, **{"keep-daily": 3})], [], {}).namespaces, [])

    def test_prune_job_without_keep_values_ignored(self) -> None:
        self.assertEqual(propose([], [], [prune_job()], [], {}).namespaces, [])

    def test_other_kinds_ignored(self) -> None:
        verify = {**prune_job(**{"keep-daily": 3}), "kind": "verify"}
        self.assertEqual(propose([], [], [verify], [], {}).namespaces, [])


if __name__ == "__main__":
    unittest.main()
