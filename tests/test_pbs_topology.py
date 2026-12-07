import unittest
from datetime import UTC, datetime, timedelta

from app.services.pbs_topology import build_topology

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)


def conn(id, cluster_id, name, fingerprint="", namespace=""):
    return {
        "id": id,
        "cluster_id": cluster_id,
        "name": name,
        "api_url": f"https://{name}.int.example.de:8007",
        "fingerprint": fingerprint,
        "namespace": namespace,
    }


def usage(pbs_id, store, pct):
    return {"pbs_id": pbs_id, "store": store, "used_bytes": pct, "total_bytes": 100, "estimated_full_at": None}


def job(pbs_id, job_id, store, remote="", remote_store="", ns="", remote_ns="", state="OK", direction="pull", **kw):
    return {
        "pbs_id": pbs_id,
        "job_id": job_id,
        "direction": direction,
        "store": store,
        "ns": ns,
        "remote_name": remote,
        "remote_host": kw.get("remote_host", ""),
        "remote_fingerprint": kw.get("remote_fingerprint", ""),
        "remote_store": remote_store,
        "remote_ns": remote_ns,
        "schedule": "daily",
        "last_run_state": state,
        "last_run_at": NOW if state else None,
        "next_run_at": None,
        "remote_pbs_id": kw.get("remote_pbs_id"),
        "running_since": kw.get("running_since"),
    }


def target(server, datastore, fingerprint="", namespace=""):
    return {
        "storage_id": f"st-{datastore}",
        "server": server,
        "fingerprint": fingerprint,
        "datastore": datastore,
        "namespace": namespace,
    }


BERLIN = conn(1, 10, "pbs-berlin", fingerprint="AA:01")
HAMBURG_FOR_BERLIN = conn(2, 10, "pbs-hamburg", fingerprint="FF:02", namespace="berlin")
KIEL = conn(3, 20, "pbs-kiel", fingerprint="CC:03")
HAMBURG_FOR_KIEL = conn(4, 20, "pbs-hamburg", fingerprint="FF:02", namespace="kiel")


def names(topology):
    return [[(g["server"], [n["store"] for n in g["stores"]]) for g in column] for column in topology["columns"]]


class TopologyTests(unittest.TestCase):
    def build(self, cluster_id, targets, connections, jobs=(), usages=()):
        return build_topology(cluster_id, targets, list(connections), list(jobs), list(usages), now=NOW)

    def test_primary_then_pull_copy(self) -> None:
        topo = self.build(
            20,
            [target("pbs-kiel", "nas-kiel")],
            [BERLIN, HAMBURG_FOR_BERLIN, KIEL, HAMBURG_FOR_KIEL],
            [
                job(
                    4,
                    "s-kiel",
                    "nas-pve-hamburg",
                    ns="kiel",
                    remote="kiel",
                    remote_store="nas-kiel",
                    remote_pbs_id=3,
                )
            ],
            [usage(3, "nas-kiel", 40), usage(4, "nas-pve-hamburg", 76), usage(4, "nas-offsite-hamburg", 18)],
        )
        self.assertEqual(names(topo), [[("pbs-kiel", ["nas-kiel"])], [("pbs-hamburg", ["nas-pve-hamburg"])]])
        primary, sync = topo["edges"]
        self.assertEqual((primary["kind"], primary["from"]), ("primary", "cluster"))
        self.assertEqual((sync["kind"], sync["state"], sync["to_ns"]), ("sync", "ok", "kiel"))
        copy = topo["columns"][1][0]["stores"][0]
        self.assertEqual((copy["pct"], copy["incoming"][0]["source_label"]), (76, "pbs-kiel/nas-kiel"))

    def test_namespace_of_other_cluster_is_not_followed(self) -> None:
        # pbs-hamburg pulls two namespaces into one store; the berlin copy must not
        # show up on kiel's card and vice versa.
        jobs = [
            job(
                4,
                "s-kiel",
                "nas-pve-hamburg",
                ns="kiel",
                remote="kiel",
                remote_store="nas-kiel",
                remote_pbs_id=3,
            ),
            job(
                2,
                "s-berlin",
                "nas-pve-hamburg",
                ns="berlin",
                remote="berlin",
                remote_store="nas-b1",
                remote_pbs_id=1,
            ),
        ]
        topo = self.build(
            10, [target("pbs-berlin", "nas-b1")], [BERLIN, HAMBURG_FOR_BERLIN, KIEL, HAMBURG_FOR_KIEL], jobs
        )
        self.assertEqual([e["job_id"] for e in topo["edges"] if e["kind"] == "sync"], ["s-berlin"])

    def test_mutual_backup_draws_back_edge_without_looping(self) -> None:
        jobs = [
            job(4, "to-hamburg", "nas-hamburg", remote="kiel", remote_store="nas-kiel", remote_pbs_id=3),
            job(3, "to-kiel", "nas-kiel", ns="hamburg", remote="hamburg", remote_store="nas-hamburg", remote_pbs_id=4),
        ]
        topo = self.build(20, [target("pbs-kiel", "nas-kiel")], [KIEL, HAMBURG_FOR_KIEL], jobs)
        self.assertEqual(names(topo), [[("pbs-kiel", ["nas-kiel"])], [("pbs-hamburg", ["nas-hamburg"])]])
        back = [e for e in topo["edges"] if e.get("job_id") == "to-kiel"]
        self.assertEqual(len(back), 1)
        self.assertTrue(back[0]["back"])

    def test_unregistered_remote_and_local_sync(self) -> None:
        jobs = [
            job(1, "local", "nas-off", remote_store="nas-b1"),
            job(
                1,
                "push",
                "nas-b1",
                remote="offsite",
                remote_store="vault",
                direction="push",
                remote_host="backup.example.org",
                state="error: timeout",
            ),
        ]
        topo = self.build(
            10, [target("pbs-berlin", "nas-b1")], [BERLIN], jobs, [usage(1, "nas-b1", 83), usage(1, "nas-off", 11)]
        )
        self.assertEqual(
            names(topo),
            [[("pbs-berlin", ["nas-b1"])], [("offsite", ["vault"]), ("pbs-berlin", ["nas-off"])]],
        )
        unregistered = topo["columns"][1][0]
        self.assertFalse(unregistered["registered"])
        self.assertIsNone(unregistered["stores"][0]["pct"])
        states = {e["job_id"]: e["state"] for e in topo["edges"] if e["kind"] == "sync"}
        self.assertEqual((states["local"], states["push"]), ("ok", "failed"))

    def test_without_pve_targets_the_clusters_pbs_are_shown(self) -> None:
        topo = self.build(
            10, [], [BERLIN, HAMBURG_FOR_BERLIN, KIEL], [], [usage(1, "nas-b1", 83), usage(2, "other", 5)]
        )
        # pbs-hamburg is limited to a namespace here, so its unrelated stores stay hidden.
        self.assertEqual(names(topo), [[("pbs-berlin", ["nas-b1"])]])
        self.assertEqual(topo["edges"], [])

    def test_unrelated_stores_of_a_used_pbs_are_hidden(self) -> None:
        topo = self.build(
            10, [target("pbs-berlin", "nas-b1")], [BERLIN], [], [usage(1, "nas-b1", 83), usage(1, "spare", 2)]
        )
        self.assertEqual(names(topo), [[("pbs-berlin", ["nas-b1"])]])
        self.assertEqual(len(topo["edges"]), 1)

    def test_running_job_is_running_not_never(self) -> None:
        jobs = [job(1, "local", "nas-off", remote_store="nas-b1", state="", running_since=NOW)]
        topo = self.build(10, [target("pbs-berlin", "nas-b1")], [BERLIN], jobs)
        sync = next(e for e in topo["edges"] if e["kind"] == "sync")
        self.assertEqual((sync["state"], sync["running_since"]), ("running", NOW))

    def test_minor_primary_target_that_is_also_a_copy_stands_behind_its_source(self) -> None:
        # pve-hamburg backs up to pbs-hamburg; pbs-berlin pulls that into
        # nas-off, where one VM (the PBS itself) also backs up directly.
        hamburg = conn(6, 40, "pbs-hamburg", fingerprint="FF:02")
        berlin = conn(7, 40, "pbs-berlin", fingerprint="AA:01")
        topo = build_topology(
            40,
            [target("pbs-hamburg", "nas-pve-hamburg", "FF:02"), target("pbs-berlin", "nas-off", "AA:01")],
            [hamburg, berlin],
            [job(7, "s-hamburg", "nas-off", remote="hamburg", remote_store="nas-pve-hamburg", remote_pbs_id=6)],
            [usage(6, "nas-pve-hamburg", 76), usage(7, "nas-off", 11), usage(7, "nas-b1", 83)],
            now=NOW,
            vms_by_storage={"st-nas-pve-hamburg": 8, "st-nas-off": 1},
        )
        self.assertEqual(names(topo), [[("pbs-hamburg", ["nas-pve-hamburg"])], [("pbs-berlin", ["nas-off"])]])
        lines = {(line["kind"], line["to"]): line for line in topo["lines"]}
        main = lines[("primary", "ds-0")]
        side = lines[("primary", "ds-1")]
        self.assertEqual((main["minor"], main["span"]), (False, 1))
        self.assertEqual((side["minor"], side["span"]), (True, 2))
        self.assertEqual((lines[("sync", "ds-1")]["span"], lines[("sync", "ds-1")]["back"]), (1, False))

    def test_empty_without_targets_and_connections(self) -> None:
        self.assertEqual(self.build(10, [], [KIEL])["columns"], [])

    def test_same_pbs_registered_twice_is_one_server(self) -> None:
        # Registered for two clusters under the same name: still one PBS,
        # and its sync job (read through both connections) is one edge.
        hamburg_second = conn(5, 30, "pbs-hamburg")
        jobs = [
            job(c, "s-kiel", "nas-offsite-hamburg", remote="kiel", remote_store="nas-kiel", remote_pbs_id=3)
            for c in (4, 5)
        ]
        topo = self.build(20, [target("pbs-kiel", "nas-kiel")], [KIEL, HAMBURG_FOR_KIEL, hamburg_second], jobs)
        self.assertEqual(names(topo), [[("pbs-kiel", ["nas-kiel"])], [("pbs-hamburg", ["nas-offsite-hamburg"])]])
        self.assertEqual(len([e for e in topo["edges"] if e["kind"] == "sync"]), 1)

    def test_target_resolved_at_sync_time_joins_the_registered_pbs(self) -> None:
        # PVE knows the PBS as pbs-dresden, Backup Sentinel as mgm-pbs-dresden.
        mgm = conn(8, 50, "mgm-pbs-dresden")
        berlin = conn(9, 50, "pbs-berlin", fingerprint="AA:01")
        side = {**target("pbs-dresden", "nas-b0-volume1"), "pbs_id": 8}
        jobs = [
            job(
                9,
                "s-dresden",
                "nas-off",
                remote="dresden",
                remote_store="nas-b0-volume1",
                remote_host="10.1.1.1",
                remote_pbs_id=8,
            )
        ]
        topo = self.build(50, [side], [mgm, berlin], jobs, [usage(8, "nas-b0-volume1", 35)])
        self.assertEqual(names(topo), [[("mgm-pbs-dresden", ["nas-b0-volume1"])], [("pbs-berlin", ["nas-off"])]])

    def test_alias_joins_pve_target_and_registered_pbs(self) -> None:
        mgm = {**conn(12, 70, "mgm-pbs-dresden"), "aliases": ["pbs-dresden"]}
        topo = self.build(70, [target("pbs-dresden", "nas-b0-volume1")], [mgm], [], [usage(12, "nas-b0-volume1", 35)])
        self.assertEqual(names(topo), [[("mgm-pbs-dresden", ["nas-b0-volume1"])]])
        self.assertEqual(topo["columns"][0][0]["stores"][0]["pct"], 35)


class TopologyStoreTests(unittest.TestCase):
    def test_round_trip_keeps_dates(self) -> None:
        from app.services import topology_store

        topo = build_topology(
            10,
            [target("pbs-berlin", "nas-b1")],
            [BERLIN],
            [job(1, "local", "nas-off", remote_store="nas-b1")],
            [usage(1, "nas-b1", 83), usage(1, "nas-off", 11)],
            now=NOW,
        )
        import json

        restored = topology_store._decode(json.loads(topology_store._encode(topo)))
        self.assertEqual(restored, topo)
        self.assertEqual(restored["columns"][1][0]["stores"][0]["incoming"][0]["last_run_at"], NOW)

    def test_full_soon_marks_stores_filling_up_within_30_days(self) -> None:
        from datetime import timedelta

        from app.services import topology_store

        def store(days):
            full = NOW + timedelta(days=days) if days is not None else None
            return {"store": "x", "estimated_full_at": full}

        # The last one is under half full: its estimate does not count (status ok).
        stores = [store(10), store(25), store(45), store(None), store(10) | {"status": "ok"}]
        topo = {"columns": [[{"stores": stores}]]}
        topology_store.mark_full_soon(topo, NOW)
        self.assertEqual([s["full_soon"] for s in stores], ["critical", "warning", None, None, None])
        self.assertEqual([s["full_in_days"] for s in stores], [10, 25, None, None, None])

    def test_stores_in_a_box_are_sorted_naturally(self) -> None:
        targets = [target("pbs-berlin", s) for s in ("nas-b0-volume2", "nas-b0-volume10", "nas-b0-volume1")]
        vms = {"st-nas-b0-volume2": 24, "st-nas-b0-volume10": 3, "st-nas-b0-volume1": 20}
        topo = build_topology(10, targets, [BERLIN], [], [], now=NOW, vms_by_storage=vms)
        self.assertEqual(names(topo), [[("pbs-berlin", ["nas-b0-volume1", "nas-b0-volume2", "nas-b0-volume10"])]])

    def test_a_numbered_name_follows_the_plain_one(self) -> None:
        from app.services.pbs_topology import _natural

        stores = ["nas-pbs2-kiel", "nas-pbs-kiel", "nas-pbs10-kiel", "nas-pbs"]
        self.assertEqual(sorted(stores, key=_natural), ["nas-pbs", "nas-pbs-kiel", "nas-pbs2-kiel", "nas-pbs10-kiel"])
        sources = ["pbs-a/nas-pbs2-kiel", "pbs-a/nas-pbs-kiel"]
        self.assertEqual(sorted(sources, key=_natural), ["pbs-a/nas-pbs-kiel", "pbs-a/nas-pbs2-kiel"])

    def test_rings_of_a_box_stay_in_line_while_one_has_a_task_ring(self) -> None:
        from pathlib import Path

        css = Path("static/style.css").read_text()
        self.assertIn(".topo-stores:has(.has-verify, .has-gc) .topo-ring { margin-inline: 6px; }", css)
        self.assertIn(".topo-stores:has(.has-verify.has-gc) .topo-ring { margin-inline: 11px; }", css)


class DirectTargetTests(unittest.TestCase):
    def test_configured_storage_without_backup_job_has_no_pve_line(self) -> None:
        targets = [target("pbs-berlin", "nas-b1"), target("pbs-berlin", "nas-off")]
        jobs = [job(1, "local", "nas-off", remote_store="nas-b1")]
        topo = build_topology(10, targets, [BERLIN], jobs, [], now=NOW, vms_by_storage={"st-nas-b1": 6})
        primaries = [e["to"] for e in topo["edges"] if e["kind"] == "primary"]
        self.assertEqual(len(primaries), 1)  # nas-off is only a copy here
        self.assertEqual(names(topo), [[("pbs-berlin", ["nas-b1"])], [("pbs-berlin", ["nas-off"])]])

    def test_without_job_data_every_configured_storage_counts(self) -> None:
        targets = [target("pbs-berlin", "nas-b1"), target("pbs-berlin", "nas-off")]
        topo = build_topology(10, targets, [BERLIN], [], [], now=NOW)
        self.assertEqual(len([e for e in topo["edges"] if e["kind"] == "primary"]), 2)


class SyncedGuestTests(unittest.TestCase):
    FH = conn(6, 40, "pbs-hamburg", fingerprint="FF:02")
    BERLIN = conn(7, 40, "pbs-berlin", fingerprint="AA:01")

    def build(self, present, windows=None):
        # pve-hamburg backs up to nas-pve-hamburg; pbs-berlin pulls that into
        # nas-off, where one guest (8, the PBS VM) also backs up directly.
        return build_topology(
            40,
            [target("pbs-hamburg", "nas-pve-hamburg", "FF:02"), target("pbs-berlin", "nas-off", "AA:01")],
            [self.FH, self.BERLIN],
            [job(7, "s-hamburg", "nas-off", remote="hamburg", remote_store="nas-pve-hamburg", remote_pbs_id=6)],
            [],
            now=NOW,
            guests_by_storage={"st-nas-pve-hamburg": {1, 2, 3}, "st-nas-off": {8}},
            present_by_store=present,
            copy_windows=windows,
        )

    def stores(self, topo):
        return {s["store"]: s for column in topo["columns"] for g in column for s in g["stores"]}

    def test_counts_what_lies_in_the_copy_not_what_is_configured(self) -> None:
        # Only 1 and 2 have arrived in nas-off so far; 8 is a direct backup.
        fresh = NOW - timedelta(hours=10)
        topo = self.build(
            {
                ("pbs-hamburg", "nas-pve-hamburg"): dict.fromkeys((1, 2, 3), fresh),
                ("pbs-berlin", "nas-off"): dict.fromkeys((1, 2, 8), fresh),
            }
        )
        stores = self.stores(topo)
        self.assertEqual(stores["nas-off"]["synced_vms"], 2)
        self.assertEqual(stores["nas-off"]["stale_vms"], [])
        self.assertEqual(stores["nas-pve-hamburg"]["synced_vms"], 0)  # receives no sync

    def test_old_copies_count_as_stale(self) -> None:
        # 3 was last copied in January: it lies there, but the sync no
        # longer brings it — not counted as synced. 2 is 8 days old: stale
        # by default, current where a weekly job gives 9 days.
        old, week = datetime(2026, 1, 24, 5, 58, tzinfo=UTC), NOW - timedelta(days=8)
        present = {("pbs-berlin", "nas-off"): {1: NOW - timedelta(hours=10), 2: week, 3: old}}
        stores = self.stores(self.build(present))
        self.assertEqual(stores["nas-off"]["synced_vms"], 1)
        self.assertEqual(stores["nas-off"]["stale_vms"], [{"vmid": 2, "latest": week}, {"vmid": 3, "latest": old}])
        stores = self.stores(self.build(present, {"pbs:pbs-berlin": 9}))
        self.assertEqual(stores["nas-off"]["synced_vms"], 2)
        self.assertEqual(stores["nas-off"]["stale_vms"], [{"vmid": 3, "latest": old}])

    def test_without_location_data_no_count(self) -> None:
        self.assertIsNone(self.stores(self.build(None))["nas-off"]["synced_vms"])
