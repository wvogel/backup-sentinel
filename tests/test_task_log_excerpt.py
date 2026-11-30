"""The excerpt of a failed task's log (pure): the error lines and the end of the log, capped."""

import unittest

from app.services import task_log_excerpt as x

# A failed verify, as the log FILE shows it (each line with a timestamp; names neutral).
FILE = [
    "2026-11-29T21:28:01+01:00: verify group store-a:vm/103 (3 snapshots)",
    "2026-11-29T21:28:40+01:00:   verified 1000.00/2000.00 MiB in 10.00 seconds, speed 100.00/200.00 MiB/s (0 errors)",
    "2026-11-29T21:30:42+01:00:   verified 15600.43/55244.00 MiB in 65.98 seconds, speed 236.46/837.34 MiB/s (1 errors)",
    "2026-11-29T21:30:42+01:00: verify store-a:vm/103/2026-11-10T18:00:06Z/drive-scsi4.img.fidx failed: chunks"
    " could not be verified",
    "2026-11-29T21:31:55+01:00: chunk 29dd7cdda6a68079b6e286b4bf6c1135f463a7374a72ecf7255eb8807042f44b was marked"
    " as corrupt",
    "2026-11-29T21:34:07+01:00: Failed to verify the following snapshots/groups:",
    "2026-11-29T21:34:07+01:00: TASK ERROR: verification failed - please check the log for details",
]
MANIFEST = (
    "2026-11-30T05:28:35+01:00: verify store-b:vm/119/2026-11-12T09:51:26Z - manifest load error: unable to load blob"
    " '\"/mnt/store-b/vm/119/2026-11-12T09:51:26Z/index.json.blob\"' - No such file or directory (os error 2)"
)


def api(lines: list[str]) -> list[str]:
    """The same lines as the PBS API answers them (`t` without the timestamp)."""
    return [x.strip_stamp(line) for line in lines]


class ErrorLineTests(unittest.TestCase):
    def test_the_sample_lines_are_errors_and_a_step_without_errors_is_not(self) -> None:
        for lines in (FILE, api(FILE)):
            self.assertEqual([x.is_error(line) for line in lines], [False, False, True, True, True, True, True])
        self.assertTrue(x.is_error(MANIFEST))
        self.assertTrue(x.is_error(x.strip_stamp(MANIFEST)))

    def test_progress_and_ordinary_lines_are_no_errors(self) -> None:
        for line in (
            "percentage done: 50.00% (1/2 groups) failed",
            "processed 40% (1200000 chunks)",
            "INFO:  45% (2.0 GiB of 4.0 GiB) in 10s, read: 200 MiB/s, write: 10 MiB/s",
            "verify group store-a:vm/100 (2 snapshots)",
            "TASK OK",
            "",
        ):
            self.assertFalse(x.is_error(line), line)
        for line in ("TASK WARNINGS: 2", "WARN: guest agent not running", "ERROR: Backup of VM 100 failed - x"):
            self.assertTrue(x.is_error(line), line)


class ExcerptTests(unittest.TestCase):
    def test_a_short_log_is_kept_whole_without_marker(self) -> None:
        for lines in (FILE, api(FILE)):
            text = x.excerpt(lines)
            self.assertEqual(text.splitlines(), lines)
            self.assertNotIn("…", text)

    def test_errors_far_up_and_the_tail_with_one_marker_per_gap(self) -> None:
        lines = [f"ok line {i}" for i in range(50)] + [MANIFEST] + [f"later {i}" for i in range(40)] + FILE[-1:]
        out = x.excerpt(lines).splitlines()
        self.assertEqual(out[0], "… 50 …")
        self.assertEqual(out[1], MANIFEST)
        self.assertEqual(out[2], f"… {40 - x.TAIL + 1} …")
        self.assertEqual(out[3:], lines[-x.TAIL :])
        self.assertEqual(x.skipped(out[0]), 50)
        self.assertIsNone(x.skipped(out[1]))
        # no ellipsis anywhere but in the markers
        self.assertEqual([line for line in out if "…" in line], [out[0], out[2]])

    def test_the_same_error_text_is_kept_once_with_or_without_timestamp(self) -> None:
        lines = [MANIFEST, x.strip_stamp(MANIFEST), "2026-11-30T06:00:00+01:00: " + x.strip_stamp(MANIFEST)]
        lines += [f"filler {i}" for i in range(30)]
        out = x.excerpt(lines).splitlines()
        self.assertEqual(sum(1 for line in out if "manifest load error" in line), 1)

    def test_caps_lines_and_bytes(self) -> None:
        lines = [f"error number {i}: unable to read chunk {'a' * 300}" for i in range(500)] + ["TASK ERROR: x"]
        text = x.excerpt(lines)
        self.assertLessEqual(len(text.splitlines()), x.MAX_LINES)
        self.assertLessEqual(len(text.encode()), x.MAX_BYTES)
        self.assertTrue(text.endswith("TASK ERROR: x"))  # the end of the log is never left out
        many = [f"failed {i}" for i in range(200)] + [f"tail {i}" for i in range(20)]
        out = x.excerpt(many).splitlines()
        self.assertLessEqual(len(out), x.MAX_LINES)
        self.assertEqual(len(out), x.MAX_LINES)  # filled up: consecutive error lines need no marker between them
        self.assertEqual(out[: x.MAX_LINES - x.TAIL - 1], [f"failed {i}" for i in range(x.MAX_LINES - x.TAIL - 1)])
        self.assertEqual(x.skipped(out[x.MAX_LINES - x.TAIL - 1]), 200 - (x.MAX_LINES - x.TAIL - 1) + 20 - x.TAIL)

    def test_a_very_long_line_is_cut_without_mark_and_an_empty_log_gives_nothing(self) -> None:
        text = x.excerpt(["failed: " + "b" * 5000])
        self.assertEqual(len(text), x.LINE_MAX)
        self.assertNotIn("…", text)
        self.assertEqual(x.excerpt([]), "")
        self.assertEqual(x.excerpt(["", "  "]), "")


class ReadBackTests(unittest.TestCase):
    def test_the_first_reason_skips_counts_headings_and_the_summary(self) -> None:
        text = x.excerpt(FILE)
        self.assertEqual(
            x.first_reason(text),
            "verify store-a:vm/103/2026-11-10T18:00:06Z/drive-scsi4.img.fidx failed: chunks could not be verified",
        )
        self.assertEqual(x.first_reason("TASK ERROR: verification failed - please check the log for details"), "")
        self.assertEqual(x.first_reason(None), "")
        self.assertTrue(x.first_reason(x.excerpt([MANIFEST, FILE[-1]])).startswith("verify store-b:vm/119/"))

    def test_notification_lines_leave_out_the_summary_and_are_capped(self) -> None:
        lines = x.notification_lines(x.excerpt(FILE)).splitlines()
        self.assertEqual(len(lines), 4)
        self.assertFalse(any(line.startswith("TASK ERROR") for line in lines))
        self.assertFalse(any(line[:4].isdigit() for line in lines))  # without timestamps
        many = "\n".join(f"failed {i} {'c' * 400}" for i in range(20))
        out = x.notification_lines(many)
        self.assertEqual(len(out.splitlines()), 4)  # 5 lines of 200 would pass 900 characters
        self.assertLessEqual(len(out), 900)
        self.assertEqual(x.notification_lines(""), "")


if __name__ == "__main__":
    unittest.main()
