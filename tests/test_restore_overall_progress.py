"""Overall restore progress across a multi-disk guest: cumulative bytes read across
all disks (pbs-restore resets "read" per disk) over the guest's total disk size, so
the bar/ETA reflect the whole VM instead of restarting 0–100% per volume."""

import unittest
from unittest import mock

from app.services import restore_worker
from app.services.restore_server import overall_restore_fields

G = 1024**3


class OverallRestoreFieldsTests(unittest.TestCase):
    def test_percent_from_cumulative_over_total(self) -> None:
        out = overall_restore_fields(80 * G, 200 * G)
        self.assertEqual(out["percent"], 40)
        self.assertEqual(out["bytes_done"], 80 * G)
        self.assertEqual(out["bytes_total"], 200 * G)
        self.assertEqual(out["phase"], "restoring")

    def test_caps_at_100_and_finalizing(self) -> None:
        out = overall_restore_fields(205 * G, 200 * G)  # rounding/zeroes can overshoot
        self.assertEqual(out["percent"], 100)
        self.assertEqual(out["bytes_done"], 200 * G)  # clamped to the total
        self.assertEqual(out["phase"], "finalizing")

    def test_none_when_total_unknown(self) -> None:
        self.assertIsNone(overall_restore_fields(10 * G, None))
        self.assertIsNone(overall_restore_fields(10 * G, 0))


class ProgressUpdaterTests(unittest.TestCase):
    def test_cumulative_across_disks_is_monotonic(self) -> None:
        # Two 100G disks → 200G total. Feed disk0 0→100G, then disk1 0→100G, exactly
        # as pbs-restore logs it (read resets at the second disk).
        class Server:
            def restore_total_bytes(self, vmid, guest_type="qemu"):
                return 200 * G

        writes: list[dict] = []
        with (
            mock.patch.object(restore_worker.db_restore, "update_run", lambda run_id, **kw: writes.append(kw)),
            mock.patch.object(restore_worker.db_restore, "get_run", lambda run_id: None),
        ):
            on_progress = restore_worker._progress_updater(Server(), run_id=1, vmid=9000)
            for r in (0, 50 * G, 100 * G):
                on_progress({"drive": "drive-scsi0", "percent": 0, "bytes_done": r})
            for r in (0, 50 * G, 100 * G):  # second disk: "read" starts over at 0
                on_progress({"drive": "drive-scsi1", "percent": 0, "bytes_done": r})

        pcts = [w["percent"] for w in writes]
        self.assertEqual(pcts, [0, 25, 50, 50, 75, 100])  # climbs across BOTH disks
        self.assertEqual(pcts, sorted(pcts))  # never jumps back
        # The second disk entering at 0 must not drop below the first disk's finish.
        self.assertGreaterEqual(min(pcts[3:]), 50)

    def test_falls_back_to_per_disk_when_total_unknown(self) -> None:
        class Server:
            def restore_total_bytes(self, vmid, guest_type="qemu"):
                return 0  # can't determine the total yet

        writes: list[dict] = []
        with (
            mock.patch.object(restore_worker.db_restore, "update_run", lambda run_id, **kw: writes.append(kw)),
            mock.patch.object(restore_worker.db_restore, "get_run", lambda run_id: None),
        ):
            on_progress = restore_worker._progress_updater(Server(), run_id=1, vmid=9000)
            on_progress({"drive": "drive-scsi0", "percent": 7, "bytes_done": 7 * G})
        # No total → the raw per-disk percent is kept (no wrong overall number).
        self.assertEqual(writes[-1]["percent"], 7)

    def test_records_per_disk_progress_for_the_disk_bar(self) -> None:
        class Server:
            def restore_total_bytes(self, vmid, guest_type="qemu"):
                return 200 * G

        writes: list[dict] = []
        with (
            mock.patch.object(restore_worker.db_restore, "update_run", lambda run_id, **kw: writes.append(kw)),
            # Resumed run: scsi0 was already done before the app restart.
            mock.patch.object(restore_worker.db_restore, "get_run", lambda run_id: {"disk_progress": {"scsi0": 100}}),
        ):
            on_progress = restore_worker._progress_updater(Server(), run_id=1, vmid=9000)
            on_progress({"drive": "drive-scsi1", "percent": 10, "bytes_done": 10 * G})
            on_progress({"drive": "drive-scsi1", "percent": 42, "bytes_done": 42 * G})
            on_progress({"drive": "drive-scsi2", "percent": 3, "bytes_done": 1 * G})
        self.assertEqual(writes[1]["disk_progress"], {"scsi0": 100, "scsi1": 42})
        # Moving on to the next disk marks the previous one complete.
        self.assertEqual(writes[2]["disk_progress"], {"scsi0": 100, "scsi1": 100, "scsi2": 3})

    def _profiled(self, feed: list[dict]) -> list[int]:
        """Percents written for a 100G disk whose first 25G hold data, the rest is empty."""

        class Server:
            def restore_total_bytes(self, vmid, guest_type="qemu"):
                return 100 * G

        marks = [min(25 * G, (i + 1) * G) for i in range(100)]
        run = {"data_profile": {"scsi0": {"size": 100 * G, "data": 25 * G, "marks": marks, "zero": "plain"}}}
        writes: list[dict] = []
        with (
            mock.patch.object(restore_worker.db_restore, "update_run", lambda run_id, **kw: writes.append(kw)),
            mock.patch.object(restore_worker.db_restore, "get_run", lambda run_id: run),
        ):
            on_progress = restore_worker._progress_updater(Server(), run_id=1, vmid=9000)
            for p in feed:
                on_progress({"drive": "drive-scsi0", **p})
        self.assertEqual([w["bytes_done"] for w in writes], [p["bytes_done"] for p in feed])  # read bytes stay
        return [w["percent"] for w in writes]

    def test_with_the_index_profile_the_percent_counts_the_data_not_the_position(self) -> None:
        pcts = self._profiled(
            [
                {"percent": 10, "bytes_done": 10 * G, "zero_bytes": 0},
                {"percent": 25, "bytes_done": 25 * G, "zero_bytes": 0},
                {"percent": 60, "bytes_done": 60 * G, "zero_bytes": 35 * G},  # racing through the empty rest
                {"percent": 100, "bytes_done": 100 * G, "zero_bytes": 75 * G},
            ]
        )
        # without the profile: 10, 25, 60, 100. With it the data is done at 25G and the rest adds nothing.
        self.assertEqual(pcts, [40, 99, 99, 100])

    def test_a_profile_the_restores_zero_count_refutes_is_dropped(self) -> None:
        pcts = self._profiled(
            [
                {"percent": 10, "bytes_done": 10 * G, "zero_bytes": 0},
                {"percent": 50, "bytes_done": 50 * G, "zero_bytes": 0},  # the profile expected 25G of zeroes
                {"percent": 70, "bytes_done": 70 * G, "zero_bytes": 0},
            ]
        )
        self.assertEqual(pcts, [40, 50, 70])  # back to the position on the disk, never backwards


if __name__ == "__main__":
    unittest.main()
