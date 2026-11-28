import unittest

from app.services import job_inventory

VMS = [
    {"vmid": 100, "node_name": "pve1", "pool": "web"},
    {"vmid": 101, "node_name": "pve1", "pool": ""},
    {"vmid": 102, "node_name": "pve2", "pool": "web"},
    {"vmid": 103, "node_name": "pve2", "pool": ""},
]


def job(**kw):
    return {"id": "backup-a", "storage": "store-a", "schedule": "02:00", "enabled": 1, **kw}


class NormalisePveJobsTests(unittest.TestCase):
    def test_pve_all_with_exclude(self) -> None:
        [j] = job_inventory.normalise_pve_jobs([job(all=1, exclude="101,103")], VMS)
        self.assertEqual(j["vmids"], [100, 102])
        self.assertEqual(j["kind"], "backup")
        self.assertEqual(j["job_id"], "backup-a")
        self.assertEqual(j["storage"], "store-a")
        self.assertEqual(j["node"], "")

    def test_pve_vmid_list_drops_deleted_guests(self) -> None:
        [j] = job_inventory.normalise_pve_jobs([job(vmid="100,101,999")], VMS)
        self.assertEqual(j["vmids"], [100, 101])

    def test_pve_pool_job_expands(self) -> None:
        [j] = job_inventory.normalise_pve_jobs([job(pool="web", node="pve2")], VMS)
        self.assertEqual(j["vmids"], [102])
        self.assertEqual(j["node"], "pve2")

    def test_pve_disabled_job_kept_with_enabled_false(self) -> None:
        [j] = job_inventory.normalise_pve_jobs([job(enabled=0, vmid="100", comment="x")], VMS)
        self.assertFalse(j["enabled"])
        self.assertEqual(j["comment"], "x")
        self.assertEqual(j["raw"]["id"], "backup-a")


if __name__ == "__main__":
    unittest.main()
