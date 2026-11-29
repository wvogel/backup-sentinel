"""Task 9c: PVE prunes by itself (storage or backup-job retention) - stored by the sync, compared with the other
rules per namespace, shown as a warning (gated: database tests truncate tables)."""

import os
import unittest

from app.services import proxmox

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db
from app.i18n import set_language
from app.services.conductor import pve_prune

HOST, STORE = "pbs-frankfurt.example.com", "nas-a"


def storage(name: str, **extra) -> dict:
    return {"storage": name, "type": "pbs", "content": "backup", **extra}


def setUpModule() -> None:
    db.init_db()


class StoredRetention(unittest.TestCase):
    def test_the_storage_retention_is_kept_from_the_config(self) -> None:
        rows = proxmox.pve_storages(
            [storage("pbs-a", **{"prune-backups": "keep-daily=7"}), storage("pbs-b", maxfiles=3), storage("pbs-c")]
        )
        self.assertEqual([r["prune_backups"] for r in rows], ["keep-daily=7", "maxfiles=3", ""])


class PvePruneCase(unittest.TestCase):
    def setUp(self) -> None:
        set_language("de")
        self.addCleanup(set_language, "de")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, scheduled_jobs, conductor_datastore, conductor_namespace, conductor_route,"
                " conductor_pbs RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        with db.connect() as conn, conn.cursor() as cur:
            for vmid in (100, 101, 102):
                cur.execute(
                    "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'n1', %s, %s, 'daily')",
                    (self.cid, vmid, f"vm{vmid}"),
                )
            conn.commit()
        db.upsert_pbs_connection(
            self.cid,
            {"name": "pbs-frankfurt", "api_url": f"https://{HOST}:8007", "api_token_id": "t", "api_token_secret": "s"},
        )
        self.pid = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "berlin",
              "pbs_id": self.pid}],
        )  # fmt: skip

    def storages(self, text: str = "") -> None:
        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([storage("pbs-a", **({"prune-backups": text} if text else {}))])
        )

    def jobs(self, *jobs: dict) -> None:
        rows = []
        for job in jobs:
            raw = {"id": job["id"], "storage": "pbs-a", "schedule": "21:00", **job.get("raw", {})}
            rows.append({"kind": "backup", "job_id": job["id"], "storage": "pbs-a", "schedule": "21:00",
                         "enabled": True, "comment": "", "node": "", "vmids": job["vmids"], "raw": raw})  # fmt: skip
        db.replace_scheduled_jobs(("cluster", self.cid), rows)

    def pbs_job(self, **config) -> None:
        raw = {"id": "daily-prune", "store": STORE, "schedule": "0:30", **config}
        db.replace_scheduled_jobs(
            ("pbs", self.pid),
            [{"kind": "prune", "job_id": "daily-prune", "store": STORE, "ns": raw.get("ns", ""), "schedule": "0:30",
              "enabled": True, "comment": "", "raw": raw}],
            kinds={"prune"},
        )  # fmt: skip

    def test_a_storage_retention_covers_the_guests_of_its_jobs(self) -> None:
        self.storages("keep-last=3")
        self.jobs({"id": "backup-1", "vmids": [100, 101]})
        (entry,) = pve_prune.entries(self.cid)
        self.assertEqual((entry.kind, entry.ident, dict(entry.keep)), ("storage", "pbs-a", {"keep-last": 3}))
        self.assertEqual([vmid for vmid, _name in entry.guests], [100, 101])
        self.assertEqual(entry.place, (HOST, STORE, "berlin"))

    def test_a_job_retention_overrides_the_storage_for_its_guests(self) -> None:
        self.storages("keep-last=3")
        self.jobs(
            {"id": "backup-1", "vmids": [100], "raw": {"prune-backups": "keep-daily=7"}},
            {"id": "backup-2", "vmids": [101]},
            {"id": "backup-3", "vmids": [102], "raw": {"prune-backups": "keep-all=1"}},  # this job: PVE keeps all
        )
        found = {(e.kind, e.ident): e for e in pve_prune.entries(self.cid)}
        self.assertEqual(set(found), {("storage", "pbs-a"), ("job", "backup-1")})
        self.assertEqual([v for v, _n in found[("storage", "pbs-a")].guests], [101])
        self.assertEqual(dict(found[("job", "backup-1")].keep), {"keep-daily": 7})

    def test_a_guest_covered_by_two_jobs_is_in_both(self) -> None:
        self.storages()
        self.jobs(
            {"id": "daily", "vmids": [100], "raw": {"prune-backups": "keep-daily=7"}},
            {"id": "weekly", "vmids": [100], "raw": {"prune-backups": "keep-weekly=4"}},
        )
        found = {e.ident: [v for v, _n in e.guests] for e in pve_prune.entries(self.cid)}
        self.assertEqual(found, {"daily": [100], "weekly": [100]})

    def test_legacy_maxfiles_and_keep_all(self) -> None:
        db.replace_pve_storages(self.cid, proxmox.pve_storages([storage("pbs-a", maxfiles=2)]))
        self.jobs({"id": "backup-1", "vmids": [100]})
        (entry,) = pve_prune.entries(self.cid)
        self.assertEqual(dict(entry.keep), {"keep-last": 2})
        self.storages("keep-all=1")
        self.assertEqual(pve_prune.entries(self.cid), [])

    def test_the_comparison_against_the_pbs_job_and_sentinel(self) -> None:
        self.storages("keep-last=3")
        self.jobs({"id": "backup-1", "vmids": [100]})
        self.pbs_job(**{"keep-daily": 30})
        (entry,) = pve_prune.entries(self.cid)
        found = pve_prune.compare(entry)["daily"]
        self.assertEqual(
            (found.pve.count, found.pbs.count, found.combined.count, found.verdict), (3, 30, 3, "decisive")
        )
        # Sentinel's retention counts once the datastore is in dry run (or active).
        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        db.set_conductor_namespace(HOST, STORE, "berlin", {"keep-last": 2}, None)
        found = pve_prune.compare(entry)["daily"]
        self.assertEqual((found.sentinel.count, found.combined.count, found.verdict), (2, 2, "laxer"))

    def test_the_box_says_in_numbers_who_decides(self) -> None:
        self.storages("keep-last=3")
        self.jobs({"id": "backup-1", "vmids": [100, 101]})
        self.pbs_job(**{"keep-last": 10})
        box = pve_prune.box(db.get_cluster_by_slug("pve-berlin"))
        (item,) = box["items"]
        self.assertIn("Storage pbs-a", item["title"])
        self.assertIn("letzte 3", item["keep"])
        self.assertEqual(item["guests"], "2 VMs: vm100 (100), vm101 (101)")
        (ns,) = item["namespaces"]
        self.assertEqual(
            ns["sentence"],
            "Bei täglichen Sicherungen behält PVE allein 3 (bis 2 Tage zurück) · der PBS-Job allein 10 (bis 9 Tage"
            " zurück) · zusammen bleiben 3 → PVE ist die ausschlaggebende Regel.",
        )
        self.assertEqual(
            ns["note"], "Berechnet für eine Sicherung pro Tag; bei unregelmäßigen Sicherungen kann es abweichen."
        )
        self.assertEqual(pve_prune.counts(), {self.cid: 1})

    def test_one_guest_is_singular(self) -> None:
        self.storages("keep-last=3")
        self.jobs({"id": "backup-1", "vmids": [100]})
        (item,) = pve_prune.box(db.get_cluster_by_slug("pve-berlin"))["items"]
        self.assertEqual(item["guests"], "1 VM: vm100 (100)")
        self.assertIn("PVE ist die einzige Regel, die prunt", item["namespaces"][0]["sentence"])

    def test_no_box_without_a_pve_retention(self) -> None:
        self.storages()
        self.jobs({"id": "backup-1", "vmids": [100]})
        self.assertIsNone(pve_prune.box(db.get_cluster_by_slug("pve-berlin")))
        self.assertEqual(pve_prune.counts(), {})
