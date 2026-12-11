"""Which guest a running sync job is copying (matching) and the state of each of its volumes.
Pure: no database, no PBS."""

import unittest

from app.services.offsite_sync import guest_group, guest_places, is_match, job_source, volume_rows
from app.services.sync_log import SyncNow

HOSTS = {1: "pbs-berlin.example.de", 2: "pbs-frankfurt.example.de"}
JOB = {
    "pbs_id": 1,
    "job_id": "s-1",
    "direction": "pull",
    "store": "nas-off",
    "ns": "site-a",
    "remote_name": "pbs-frankfurt",
    "remote_host": "pbs-frankfurt.example.de:8007",
    "remote_store": "nas-a",
    "remote_ns": "",
    "remote_pbs_id": 2,
}
PLACE = ("pbs-frankfurt.example.de", "nas-a", "")


def now(group="vm/103", **kw):
    return SyncNow(group=group, snapshot="2026-11-20T19:15:01Z", **kw)


class JobSource(unittest.TestCase):
    def test_a_registered_remote_is_its_canonical_host(self):
        self.assertEqual(job_source(JOB, HOSTS), PLACE)

    def test_a_remote_that_is_not_registered_is_named_by_its_host(self):
        job = {**JOB, "remote_pbs_id": None, "remote_ns": "x/y"}
        self.assertEqual(job_source(job, HOSTS), ("pbs-frankfurt.example.de", "nas-a", "x/y"))

    def test_a_local_job_reads_its_own_pbs(self):
        job = {**JOB, "remote_name": "", "remote_host": "", "remote_pbs_id": None}
        self.assertEqual(job_source(job, HOSTS), ("pbs-berlin.example.de", "nas-a", ""))

    def test_nothing_resolvable_is_none(self):
        self.assertIsNone(job_source({**JOB, "remote_pbs_id": None, "remote_host": ""}, HOSTS))


class Matching(unittest.TestCase):
    def test_same_store_namespace_and_group(self):
        self.assertTrue(is_match(PLACE, now(), "vm/103", {PLACE}))

    def test_another_group_or_store_or_host_does_not_match(self):
        self.assertFalse(is_match(PLACE, now(), "vm/104", {PLACE}))
        self.assertFalse(is_match(PLACE, now(), "vm/103", {("pbs-frankfurt.example.de", "nas-b", "")}))
        self.assertFalse(is_match(PLACE, now(), "vm/103", {("other.example.de", "nas-a", "")}))
        self.assertFalse(is_match(PLACE, now(group="ct/103"), "vm/103", {PLACE}))

    def test_the_namespace_the_log_names_decides(self):
        place = ("pbs-frankfurt.example.de", "nas-a", "site-a")
        self.assertTrue(is_match(PLACE, now(source_ns="site-a"), "vm/103", {place}))
        self.assertFalse(is_match(PLACE, now(source_ns="site-b"), "vm/103", {place}))

    def test_without_a_header_only_the_jobs_own_source_namespace_counts(self):
        below = ("pbs-frankfurt.example.de", "nas-a", "site-a")
        self.assertFalse(is_match(PLACE, now(), "vm/103", {below}))  # a sibling namespace is not marked
        self.assertTrue(is_match(below, now(), "vm/103", {below}))
        self.assertTrue(is_match(PLACE, now(), "vm/103", {PLACE}))

    def test_no_places_no_match(self):
        self.assertFalse(is_match(PLACE, now(), "vm/103", set()))

    def test_group_of_a_guest(self):
        self.assertEqual(guest_group({"guest_type": "qemu", "vmid": 103}), "vm/103")
        self.assertEqual(guest_group({"guest_type": "lxc", "vmid": 200}), "ct/200")

    def test_places_of_a_guest_from_its_storages(self):
        targets = [
            {
                "storage_id": "pbs-a",
                "server": "pbs-berlin.example.de",
                "datastore": "store-a",
                "namespace": "",
                "pbs_id": 1,
            },
            {
                "storage_id": "pbs-b",
                "server": "elsewhere.example.de",
                "datastore": "store-b",
                "namespace": "n",
                "pbs_id": None,
            },
        ]
        self.assertEqual(
            guest_places(["pbs-a", "pbs-b", "local"], targets, HOSTS),
            {("pbs-berlin.example.de", "store-a", ""), ("elsewhere.example.de", "store-b", "n")},
        )


DISKS = [
    {"dev": "scsi0", "storage": "s", "size_bytes": 1},
    {"dev": "scsi3", "storage": "s", "size_bytes": 1},
    {"dev": "scsi4", "storage": "s", "size_bytes": 1},
    {"dev": "efidisk0", "storage": "s", "size_bytes": 1},
    {"dev": "scsi9", "storage": "s", "size_bytes": 1, "in_backup": False},
]


def states(rows):
    return [(r["key"], r["state"]) for r in rows]


class Volumes(unittest.TestCase):
    def test_done_running_and_pending_per_disk(self):
        n = now(
            archives_done={
                "drive-scsi4.img.fidx": ("22.703 GiB", "50 MiB/s"),
                "drive-efidisk0.img.fidx": ("1 MiB", "1 MiB/s"),
            },
            archive_running="drive-scsi3.img.fidx",
        )
        rows = volume_rows("qemu", DISKS, n)
        self.assertEqual(
            states(rows),
            [("scsi4", "done"), ("scsi3", "running"), ("scsi0", "pending"), ("efidisk0", "done")],
        )
        done = next(r for r in rows if r["key"] == "scsi4")
        self.assertEqual((done["size"], done["rate"]), ("22.703 GiB", "50 MiB/s"))

    def test_a_disk_an_aborted_run_left_at_the_target_is_done_not_pending(self):
        # Seen live 2026-12-07: a pull going on after the window closed on it passes the disks that are there
        # without a log line; all but the running one were shown as pending.
        n = now(archive_running="drive-scsi3.img.fidx")
        there = ["drive-scsi4.img.fidx", "drive-scsi3.img.fidx", "qemu-server.conf.blob"]
        rows = volume_rows("qemu", DISKS, n, there=there)
        self.assertEqual(
            states(rows), [("scsi4", "done"), ("scsi3", "running"), ("scsi0", "pending"), ("efidisk0", "pending")]
        )
        self.assertTrue(next(r for r in rows if r["key"] == "scsi4")["there"])

    def test_the_disks_stand_in_the_order_pbs_pulls_them(self):
        disks = [
            {"dev": d, "storage": "s", "size_bytes": 1} for d in ("efidisk0", "scsi0", "scsi1", "scsi3", "tpmstate0")
        ]
        keys = [r["key"] for r in volume_rows("qemu", disks, now())]
        self.assertEqual(keys, ["tpmstate0", "scsi3", "scsi1", "scsi0", "efidisk0"])

    def test_a_disk_left_out_of_backups_is_not_pending(self):
        self.assertNotIn("scsi9", [r["key"] for r in volume_rows("qemu", DISKS, now())])

    def test_tpm_state_archive_is_named_with_a_suffix(self):
        disks = [{"dev": "tpmstate0", "storage": "s", "size_bytes": 1}]
        n = now(archives_done={"drive-tpmstate0-backup.img.fidx": ("4 MiB", "2 MiB/s")})
        self.assertEqual(states(volume_rows("qemu", disks, n)), [("tpmstate0", "done")])

    def test_an_archive_without_a_listed_disk_is_an_extra_line_with_its_file_name(self):
        n = now(archives_done={"drive-scsi7.img.fidx": ("2 GiB", "9 MiB/s")}, archive_running="drive-scsi8.img.fidx")
        rows = volume_rows("qemu", DISKS, n)
        extra = [r for r in rows if r.get("extra")]
        self.assertEqual(
            [(r["key"], r["state"]) for r in extra],
            [("drive-scsi7.img.fidx", "done"), ("drive-scsi8.img.fidx", "running")],
        )

    def test_container_is_one_line_for_the_root_archive(self):
        disks = [{"dev": "rootfs", "storage": "s", "size_bytes": 1}]
        self.assertEqual(states(volume_rows("lxc", disks, now("ct/200"))), [("root", "pending")])
        running = now("ct/200", archive_running="root.pxar.didx")
        self.assertEqual(states(volume_rows("lxc", disks, running)), [("root", "running")])
        done = now("ct/200", archives_done={"root.pxar.didx": ("3 GiB", "30 MiB/s")})
        self.assertEqual(states(volume_rows("lxc", disks, done)), [("root", "done")])

    def test_split_container_archives_are_done_only_when_both_are(self):
        disks = [{"dev": "rootfs", "storage": "s", "size_bytes": 1}]
        half = now("ct/200", archives_done={"root.mpxar.didx": ("1 MiB", "1 MiB/s")}, archive_running="root.ppxar.didx")
        self.assertEqual(states(volume_rows("lxc", disks, half)), [("root", "running")])
        both = now(
            "ct/200",
            archives_done={"root.mpxar.didx": ("1 MiB", "1 MiB/s"), "root.ppxar.didx": ("3 GiB", "30 MiB/s")},
        )
        self.assertEqual(states(volume_rows("lxc", disks, both)), [("root", "done")])

    def test_an_incomplete_log_claims_nothing_about_the_pending_ones(self):
        n = now(archives_done={"drive-scsi4.img.fidx": ("1 GiB", "5 MiB/s")}, complete=False)
        self.assertEqual(states(volume_rows("qemu", DISKS, n)), [("scsi4", "done")])

    def test_an_ambiguous_guest_gets_only_what_the_log_says(self):
        n = now(archives_done={"drive-scsi4.img.fidx": ("1 GiB", "5 MiB/s")}, archive_running="drive-scsi3.img.fidx")
        self.assertEqual(
            states(volume_rows("qemu", DISKS, n, claim_pending=False)), [("scsi4", "done"), ("scsi3", "running")]
        )


if __name__ == "__main__":
    unittest.main()
