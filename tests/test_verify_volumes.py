"""A running verify of one snapshot, volume by volume: what its log says (pbs.verify_volumes), the sizes of
the volumes still ahead, the share and the end by the pace of the volumes through, and the tooltip's lines
with their meters."""

import unittest
from datetime import UTC, datetime, timedelta

from app.services import pbs
from app.web import activity

LOG = [
    "2026-12-20T09:41:48+01:00: verify store-a:vm/100/2026-12-17T18:39:06Z",
    "2026-12-20T09:41:48+01:00:   check qemu-server.conf.blob",
    "2026-12-20T09:41:48+01:00:   check drive-scsi2.img.fidx",
    "2026-12-20T12:49:43+01:00:   verified 1024.00/2048.00 MiB in 100.00 seconds, speed 10.24/20.48 MiB/s (0 errors)",
    "2026-12-20T12:49:43+01:00:   check drive-scsi1.img.fidx",
]
MIB = 1024 * 1024
SIZES = {"drive-scsi2.img.fidx": 2048 * MIB, "drive-scsi1.img.fidx": 4096 * MIB, "drive-scsi0.img.fidx": 1024 * MIB}
NOW = datetime(2026, 12, 20, 11, 51, 23, tzinfo=UTC)  # 100 s into scsi1
# what the group's last verify read of the volumes still ahead: less than their size
HELD = {"drive-scsi1.img.fidx": 3072 * MIB, "drive-scsi0.img.fidx": 512 * MIB}


class VerifyLogTest(unittest.TestCase):
    def test_volumes_of_the_snapshot_the_log_is_at(self):
        found = pbs.verify_volumes(LOG)
        self.assertEqual(found["snapshot"], "vm/100/2026-12-17T18:39:06Z")
        self.assertEqual([v["name"] for v in found["volumes"]], ["drive-scsi2.img.fidx", "drive-scsi1.img.fidx"])
        done, running = found["volumes"]
        self.assertEqual((done["bytes"], done["read_bytes"], done["errors"]), (2048 * MIB, 1024 * MIB, 0))
        self.assertEqual(done["rate"], 20.48 * MIB)
        self.assertNotIn("ended", running)

    def test_a_later_snapshot_of_a_group_verify_starts_anew(self):
        later = [*LOG, "x: verify store-a:vm/100/2026-12-18T18:39:06Z", "x:   check drive-scsi0.img.fidx"]
        self.assertEqual([v["name"] for v in pbs.verify_volumes(later)["volumes"]], ["drive-scsi0.img.fidx"])

    def test_a_log_without_a_snapshot_says_nothing(self):
        self.assertEqual(pbs.verify_volumes(["verify group store-a:vm/100 (2 snapshots)"]), {})


class VerifyViewTest(unittest.TestCase):
    def view(self, sizes=SIZES):
        return activity.verify_volumes(pbs.verify_volumes(LOG) | {"sizes": sizes}, NOW)

    def test_states_share_and_end(self):
        view = self.view()
        self.assertEqual([(v["name"], v["state"]) for v in view["volumes"]], [
            ("drive-scsi2.img.fidx", "done"),
            ("drive-scsi1.img.fidx", "running"),
            ("drive-scsi0.img.fidx", "open"),
        ])  # fmt: skip
        self.assertEqual((view["done"], view["count"], view["errors"]), (1, 3, 0))
        got = int(100 * 20.48 * MIB)  # 100 s at the pace of the volume through
        self.assertEqual(view["bytes_done"], 2048 * MIB + got)
        self.assertEqual(view["percent"], (2048 * MIB + got) * 100 // (7168 * MIB))
        left = (7168 * MIB - view["bytes_done"]) / (20.48 * MIB)
        self.assertEqual(view["eta"], NOW + timedelta(seconds=left))

    def test_the_running_volume_never_shows_as_through(self):
        late = activity.verify_volumes(pbs.verify_volumes(LOG) | {"sizes": SIZES}, NOW + timedelta(days=3))
        self.assertEqual(late["volumes"][1]["percent"], 98)  # cut off, capped below its size

    def test_without_sizes_there_is_no_total_and_no_end(self):
        view = self.view(sizes={})
        self.assertIsNone(view["bytes_total"])
        self.assertIsNone(view["eta"])
        self.assertIsNone(view["count"])

    def test_no_volume_no_view(self):
        self.assertIsNone(activity.verify_volumes({"percent": 40.0}, NOW))

    def test_lines_carry_a_meter_per_volume(self):
        lines = activity.verify_volume_lines(pbs.verify_volumes(LOG) | {"sizes": SIZES}, NOW)
        text = "\n".join(lines)
        self.assertIn("⟦100 ok⟧", text)
        self.assertIn(" run⟧", text)
        self.assertIn("scsi0: ⟦0⟧", text)
        self.assertEqual(sum(line.startswith(("scsi2:", "scsi1:", "scsi0:")) for line in lines), 3)
        self.assertIn("§ Volumes · 1 von 3 geprüft", lines)
        self.assertLess(
            lines.index("§ Volumes · 1 von 3 geprüft"), next(i for i, x in enumerate(lines) if x.startswith("scsi2:"))
        )
        for line in lines:  # a section line, else a "label: value" pair the tooltip lays out in two columns
            self.assertRegex(line, r"^(§ |⟦head⟧ |[^:·]{1,32}: \S)")

    def test_no_volume_through_says_no_false_zero(self):
        """One volume, still being read: the log gives no pace - no "0 %", the share is unknown."""
        progress = pbs.verify_volumes(LOG[:3]) | {"sizes": {"drive-scsi2.img.fidx": 2048 * MIB}}
        view = activity.verify_volumes(progress, NOW)
        self.assertIsNone(view["percent"])
        self.assertIsNone(view["volumes"][0]["percent"])
        text = "\n".join(activity.verify_volume_lines(progress, NOW))
        self.assertNotIn("0 %", text)
        self.assertIn("⟦? run⟧", text)

    def test_no_volume_through_uses_the_estimate_made_at_the_start(self):
        progress = pbs.verify_volumes(LOG[:3]) | {"sizes": {"drive-scsi2.img.fidx": 2048 * MIB}}
        started = datetime(2026, 12, 20, 8, 41, 48, tzinfo=UTC)  # the volume's "check" line
        now, end = started + timedelta(seconds=250), started + timedelta(seconds=1000)
        view = activity.verify_volumes(progress, now, started, end)
        self.assertTrue(view["guessed"])
        self.assertEqual(view["percent"], 25)
        text = "\n".join(activity.verify_volume_lines(progress, now, started, end))
        self.assertIn("⟦25 run⟧", text)
        self.assertIn("(geschätzt)", text)
        late = activity.verify_volumes(progress, end + timedelta(seconds=1), started, end)  # the estimate is over
        self.assertIsNone(late["percent"])

    def test_an_estimated_amount_is_marked(self):
        lines = activity.verify_volume_lines(pbs.verify_volumes(LOG) | {"sizes": SIZES, "data": HELD}, NOW)
        total = next(line for line in lines if line.startswith("Gesamt:"))
        self.assertRegex(total, r"≈ \d+ % · ≈ ")

    def test_what_the_pbs_measures_is_shown(self):
        progress = pbs.verify_volumes(LOG) | {"sizes": SIZES}
        disk = activity.verify_volume_lines(progress | {"measured": {"read": 90 * MIB, "netin": 5.0}}, NOW)
        self.assertTrue(any(line.startswith("Gemessen:") and "liest der Datastore" in line for line in disk))
        none = activity.verify_volume_lines(progress | {"measured": {"read": None}}, NOW)
        self.assertFalse(any(line.startswith("Gemessen:") for line in none))

    def test_a_groups_verify_counts_snapshots_and_says_what_was_read(self):
        """A group's verify: the whole is its snapshots, as the ring. PBS reads a chunk once per task, so the
        card guesses no share of the snapshot being read from its size; it lists what the ones through cost."""
        log = [
            *LOG[:4],
            "x: percentage done: 50.00% (1/2 snapshots)",
            "2026-12-20T12:50:00+01:00: verify store-a:vm/100/2026-12-18T18:39:06Z",
            "2026-12-20T12:50:00+01:00:   check drive-scsi2.img.fidx",
        ]
        progress = pbs.verify_volumes(log) | {"sizes": {"drive-scsi2.img.fidx": 2048 * MIB}}
        progress |= {"unit": "snapshots", "done": 1, "total": 2, "percent": 50.0}
        self.assertEqual(len(progress["history"]), 1)
        self.assertEqual(progress["history"][0]["read_bytes"], 1024 * MIB)
        now = datetime(2026, 12, 20, 11, 50, 50, tzinfo=UTC)
        lines = activity.verify_volume_lines(progress, now, datetime(2026, 12, 20, 8, 41, 48, tzinfo=UTC))
        text = "\n".join(lines)
        self.assertEqual(lines[0], "Gesamt: ⟦50 run⟧ 50 % · 1 von 2 Sicherungen geprüft")
        at = lines.index("§ Sicherungen · gelesen wird je nur Neues")
        # in the order PBS takes them: the one through, then the one being read - no share guessed from its size
        self.assertRegex(lines[at + 1], r"^17\.12\.: ⟦100 ok⟧ 19:39 · 1(,\d+)? GiB gelesen · ")
        self.assertEqual(lines[at + 2], "18.12.: ⟦? run⟧ 19:39 · wird geprüft · seit 12:50")
        self.assertEqual(len(lines), at + 3)  # nothing before the rows shown, nothing ahead
        self.assertNotIn("von 2,", text)  # the snapshot's size is not shown as work to do
        self.assertNotIn("Erfahrungswert", text)
        self.assertTrue(any(line.startswith("Fertig: ≈") for line in lines))

    def _group_task(self, through: int):
        """A group of 31 snapshots, the 5 newest unverified: PBS takes the newest first and skips the 26
        verified ones in no time at the end (as seen live). `through` of the 5 are read."""
        from types import SimpleNamespace as NS

        day = datetime(2026, 12, 21, 18, tzinfo=UTC)
        snaps = [
            NS(time=day - timedelta(days=i), ended=day - timedelta(days=i), verified=None if i < 5 else day - timedelta(days=i))
            for i in range(31)
        ]  # fmt: skip
        state = NS(
            snaps={("pbs", "store-a", "", "vm/100"): snaps},
            datastores=[NS(key=("pbs", "store-a"), verify_recheck_days=90)],
        )
        history = [
            {"snapshot_time": int((day - timedelta(days=i)).timestamp()), "read_bytes": MIB, "bytes": MIB, "seconds": 180.0, "errors": 0}
            for i in range(through)
        ]  # fmt: skip
        started = NOW - timedelta(seconds=180 * through + 60)
        progress = {
            "unit": "snapshots",
            "done": through,
            "total": 31,
            "percent": through * 100 / 31,
            "history": history,
        }
        progress |= {
            "snapshot_time": int((day - timedelta(days=through)).timestamp()),
            "volumes": [{"name": "drive-scsi0.img.fidx", "started": NOW - timedelta(seconds=60)}],
        }
        task = {"kind": "verify", "store": "store-a", "target": "vm/100", "started": started, "progress": progress}
        activity.settle_group(task, "pbs", state)
        return task, started

    def test_a_groups_verify_counts_only_what_it_really_checks(self):
        task, started = self._group_task(1)
        progress = task["progress"]
        self.assertEqual(progress["checked"], {"done": 1, "total": 5, "skipped": 26, "each": None})
        lines = activity.verify_volume_lines(progress, NOW, started)
        self.assertEqual(lines[0], "Gesamt: ⟦20 run⟧ 20 % · 1 von 5 Sicherungen geprüft")
        self.assertIn("Übersprungen: 26 Sicherungen, schon geprüft", lines)
        self.assertEqual(lines[-1], "danach: ⟦0⟧ 3 Sicherungen offen")
        # Only the first is through: it was read whole and says nothing about the later ones. Each of those
        # (the one being read, 60 s in, and 3 ahead) at the measured default - not 30 more as PBS's 1/31 says.
        each = activity.LATER_SNAPSHOT_S
        self.assertEqual(activity.group_eta(progress, NOW), NOW + timedelta(seconds=each - 60 + 3 * each))

    def test_later_snapshots_are_timed_by_the_later_ones_through_not_by_the_first(self):
        task, _started = self._group_task(3)
        progress = task["progress"]
        progress["history"][0]["seconds"] = 3600.0  # the first: read whole
        progress["history"][1]["seconds"], progress["history"][2]["seconds"] = 40.0, 50.0
        activity._later_seen.clear()
        task["progress"].pop("checked")
        from types import SimpleNamespace as NS

        state = NS(snaps={("pbs", "store-a", "", "vm/100"): self._snaps(task)}, datastores=[])
        activity.settle_group(task, "pbs", state)
        self.assertEqual(progress["checked"]["each"], 45.0)  # remembered for the datastore's next task
        # 45 s each: the one being read is 60 s in (nothing left of it), one more ahead
        self.assertEqual(activity.group_eta(progress, NOW), NOW + timedelta(seconds=45))
        activity._later_seen.clear()

    def test_a_groups_verify_is_a_group_before_pbs_logs_its_first_share(self):
        """PBS logs "percentage done" only when the first snapshot - read whole - is through. Until then the
        task's first line says it is a group: the card counts its snapshots and shows the first one's volumes."""
        from types import SimpleNamespace as NS

        log = ["2026-12-20T09:41:40+01:00: verify group store-a:vm/100 (31 snapshots)", *LOG]
        self.assertEqual(pbs._VERIFY_GROUP_COUNT_RE.search(log[0]).group(2), "31")
        progress = pbs.verify_volumes(log) | {"sizes": SIZES, "group_total": 31}
        at = datetime.fromtimestamp(progress["snapshot_time"], UTC)
        snaps = [NS(time=at - timedelta(days=i), ended=at, verified=None if i < 5 else at) for i in range(31)]
        state = NS(snaps={("pbs", "store-a", "", "vm/100"): snaps}, datastores=[])
        task = {"kind": "verify", "store": "store-a", "target": "vm/100", "started": NOW, "progress": progress}
        activity.settle_group(task, "pbs", state)
        self.assertEqual(progress["checked"], {"done": 0, "total": 5, "skipped": 26, "each": None})
        lines = activity.verify_volume_lines(progress, NOW, NOW - timedelta(hours=2))
        self.assertEqual(lines[0], "Gesamt: ⟦0 run⟧ 0 % · 0 von 5 Sicherungen geprüft")
        self.assertIn("Übersprungen: 26 Sicherungen, schon geprüft", lines)
        self.assertIn("danach: ⟦0⟧ 4 Sicherungen offen", lines)
        self.assertTrue(any(line.startswith("scsi2: ⟦100 ok⟧") for line in lines))  # the first one's volumes
        self.assertTrue(any(line.startswith("scsi1: ") for line in lines))
        # a snapshot named in the task's target stays one snapshot
        one = {"kind": "verify", "store": "store-a", "target": "vm/100/2026-12-17T18:39:06Z", "started": NOW}
        one["progress"] = pbs.verify_volumes(log) | {"group_total": 31}
        activity.settle_group(one, "pbs", state)
        self.assertNotIn("unit", one["progress"])

    def test_the_count_stored_at_the_start_is_what_the_card_counts_against(self):
        """Counted once, when the task was started: the card reads it and counts nothing anew - a backup that
        arrives meanwhile, or a state not observed yet, changes nothing."""
        task, started = self._group_task(2)
        task["progress"].pop("checked")
        task["upid"] = "UPID:pbs:stored"
        activity._stored["UPID:pbs:stored"] = 5
        try:
            activity.settle_group(task, None)  # no host, no state: the stored count is enough
            self.assertEqual(
                task["progress"]["checked"] | {"each": None}, {"done": 2, "total": 5, "skipped": 26, "each": None}
            )
            lines = activity.verify_volume_lines(task["progress"], NOW, started)
            self.assertEqual(lines[0], "Gesamt: ⟦40 run⟧ 40 % · 2 von 5 Sicherungen geprüft")
        finally:
            activity._stored.clear()
            activity._later_seen.clear()

    def test_the_ring_of_a_group_is_never_an_empty_one(self):
        """Nothing through and nothing measured: the ring shows a running task without a share (None), not 0 %
        - a 0 % ring draws nothing, and the verify would look as if it did not run."""
        task, _started = self._group_task(0)
        checked = task["progress"]["checked"]
        self.assertEqual(checked["done"], 0)
        self.assertIsNone(activity._group_share(task, checked, NOW, lambda _task: None))
        task, _started = self._group_task(2)
        self.assertEqual(activity._group_share(task, task["progress"]["checked"], NOW, lambda _task: None), 40)

    def test_an_outdated_verification_counts_as_ahead(self):
        from types import SimpleNamespace as NS

        task, _started = self._group_task(1)
        key = ("pbs", "store-a", "", "vm/100")
        snaps = [
            NS(time=s.time, ended=s.ended, verified=s.verified and s.verified - timedelta(days=200))
            for s in self._snaps(task)
        ]
        state = NS(snaps={key: snaps}, datastores=[NS(key=("pbs", "store-a"), verify_recheck_days=90)])
        activity.settle_group(task, "pbs", state)
        self.assertEqual(
            task["progress"]["checked"] | {"each": None}, {"done": 1, "total": 31, "skipped": 0, "each": None}
        )

    def _snaps(self, task):
        from types import SimpleNamespace as NS

        day = datetime(2026, 12, 21, 18, tzinfo=UTC)
        return [
            NS(time=day - timedelta(days=i), ended=day, verified=None if i < 5 else day - timedelta(days=i))
            for i in range(31)
        ]

    def test_without_a_state_the_group_stays_as_pbs_counts_it(self):
        task, started = self._group_task(1)
        del task["progress"]["checked"]
        activity.settle_group(task, None)
        self.assertNotIn("checked", task["progress"])
        lines = activity.verify_volume_lines(task["progress"], NOW, started)
        self.assertEqual(lines[0], "Gesamt: ⟦3 run⟧ 3 % · 1 von 31 Sicherungen geprüft")

    def test_a_long_group_says_how_many_are_before_and_ahead(self):
        history = [{"snapshot_time": 1795000000 + 86400 * i, "read_bytes": MIB, "bytes": MIB, "seconds": 60.0, "errors": 0} for i in range(8)]  # fmt: skip
        progress = {"unit": "snapshots", "done": 8, "total": 12, "percent": 66.6, "history": history}
        progress |= {"snapshot_time": 1796000000, "volumes": [{"name": "drive-scsi0.img.fidx", "started": NOW}]}
        lines = activity.verify_volume_lines(progress, NOW, NOW - timedelta(hours=1))
        self.assertIn("davor: ⟦100 ok⟧ 3 Sicherungen geprüft", lines)
        self.assertEqual(lines[-1], "danach: ⟦0⟧ 3 Sicherungen offen")
        self.assertEqual(sum("gelesen ·" in line for line in lines), 5)

    def test_a_running_volume_names_its_end_and_an_open_one_its_duration(self):
        lines = activity.verify_volume_lines(pbs.verify_volumes(LOG) | {"sizes": SIZES, "data": HELD}, NOW)
        self.assertRegex(
            next(x for x in lines if x.startswith("scsi1:")),
            # size and data first, as in every row
            r"^scsi1: ⟦\d+ run⟧ [\d,]+ \w+ · ≈ [\d,]+ \w+ · ≈ \d+ % · bis ≈ \d\d:\d\d$",
        )
        self.assertRegex(next(x for x in lines if x.startswith("scsi0:")), r"· offen · ≈ \d+ s$|· offen · ≈ .*min$")

    def test_the_snapshot_line_only_where_the_headline_lacks_it(self):
        progress = pbs.verify_volumes(LOG) | {"sizes": SIZES}
        self.assertFalse(any(x.startswith("Sicherung:") for x in activity.verify_volume_lines(progress, NOW)))
        with_line = activity.verify_volume_lines(progress, NOW, snapshot_line=True)
        self.assertEqual(with_line[0], "Sicherung: 17.12.2026 19:39")

    def test_one_snapshot_before_or_ahead_is_said_in_the_singular(self):
        history = [{"snapshot_time": 1795000000 + 86400 * i, "read_bytes": MIB, "bytes": MIB, "seconds": 60.0, "errors": 0} for i in range(6)]  # fmt: skip
        progress = {"unit": "snapshots", "done": 6, "total": 8, "percent": 75.0, "history": history}
        progress |= {"snapshot_time": 1796000000, "volumes": [{"name": "drive-scsi0.img.fidx", "started": NOW}]}
        lines = activity.verify_volume_lines(progress, NOW, NOW - timedelta(hours=1))
        self.assertIn("davor: ⟦100 ok⟧ 1 Sicherung geprüft", lines)
        self.assertEqual(lines[-1], "danach: ⟦0⟧ 1 Sicherung offen")

    def test_a_single_volume_gets_no_row_that_repeats_the_whole(self):
        progress = pbs.verify_volumes(LOG[:3]) | {"sizes": {"drive-scsi2.img.fidx": 2048 * MIB}}
        lines = activity.verify_volume_lines(progress, NOW)
        self.assertFalse(any(line.startswith(("§", "scsi2:")) for line in lines), lines)
        self.assertTrue(lines[0].startswith("Gesamt: ⟦? run⟧"))

    def test_an_amount_from_the_start_estimate_is_coarse(self):
        """An estimate must not look measured: two significant figures, rounded down, beside the exact total."""
        progress = pbs.verify_volumes(LOG[:3]) | {"sizes": {"drive-scsi2.img.fidx": 655360 * MIB}}
        started = datetime(2026, 12, 20, 8, 41, 48, tzinfo=UTC)
        now, end = started + timedelta(seconds=577), started + timedelta(seconds=1000)
        total = activity.verify_volume_lines(progress, now, started, end)[0]
        self.assertEqual(total, "Gesamt: ⟦57 run⟧ ≈ 57 % · ≈ 360 GiB von 640 GiB")

    def test_recent_rate_is_the_mean_of_the_last_points(self):
        rows = [{"time": i, "read_bytes": v} for i, v in enumerate([None, 10.0, 20.0, None, 30.0])]
        self.assertEqual(pbs._recent_rate(rows, "read_bytes", points=2), 25.0)
        self.assertIsNone(pbs._recent_rate([{"time": 1}], "read_bytes"))
        self.assertIsNone(pbs._recent_rate(None, "read_bytes"))

    def test_errors_are_said(self):
        bad = [line.replace("(0 errors)", "(3 errors)") for line in LOG]
        lines = activity.verify_volume_lines(pbs.verify_volumes(bad) | {"sizes": SIZES}, NOW)
        self.assertTrue(any("⟦100 bad⟧" in line for line in lines))
        self.assertTrue(any("✗ 3" in line for line in lines))


if __name__ == "__main__":
    unittest.main()


def test_how_many_snapshots_a_verify_checks_is_known_before_it_runs() -> None:
    from types import SimpleNamespace as NS

    from app.services.conductor import planner
    from app.services.conductor.model import Action

    day = datetime(2026, 12, 21, 18, tzinfo=UTC)
    snaps = [
        NS(time=day - timedelta(days=i), ended=day, verified=None if i < 5 else day - timedelta(days=i), verify_failed_at=None)
        for i in range(31)
    ]  # fmt: skip
    store = NS(verify_recheck_days=20)
    group = Action(kind="start_verify", ds=("pbs", "store-a"), ns="", group="vm/100", ignore_verified=True)
    # PBS's filter: the 5 never verified and the 10 verified more than 20 days ago
    assert planner.verify_count(group, snaps, store, day) == 15
    whole = Action(kind="start_verify", ds=("pbs", "store-a"), ns="", group="vm/100", ignore_verified=False)
    assert planner.verify_count(whole, snaps, store, day) == 31  # the filter off: every snapshot again
    one = Action(kind="start_verify", ds=("pbs", "store-a"), ns="", group="vm/100", snapshots=(day,))
    assert planner.verify_count(one, snaps, store, day) == 1
    assert planner.verify_count(group, None, store, day) is None


class SizeAndDataTest(unittest.TestCase):
    """A volume has two figures: its size (the disk) and the data the PBS reads of it. Seen live: a 15 TiB
    disk shown as "≈ 29 % · until 11:47" by its size, beside volumes shown by what was read of them."""

    def rows(self, **more):
        lines = activity.verify_volume_lines(pbs.verify_volumes(LOG) | {"sizes": SIZES} | more, NOW)
        return lines, {x.split(":")[0]: x for x in lines if x.startswith("scsi")}

    def test_the_log_says_what_was_read_of_each_archive_of_the_first_snapshot(self):
        log = [
            "t: verify group store-a:vm/100 (3 snapshots)",
            *LOG,
            "t:   verified 100.00/3072.00 MiB in 10.00 seconds, speed 10.00/307.20 MiB/s (0 errors)",
            "t: verify store-a:vm/100/2026-12-16T18:39:06Z",
            "t:   check drive-scsi2.img.fidx",
            "t:   verified 1.00/8.00 MiB in 1.00 seconds, speed 1.00/8.00 MiB/s (0 errors)",
            "t: SKIPPED: verify store-a:vm/100/2026-12-15T18:39:06Z (recently verified)",
        ]
        # the first snapshot only: of the later one just what is new was read
        self.assertEqual(pbs.verify_data(log), {"drive-scsi2.img.fidx": 2048 * MIB, "drive-scsi1.img.fidx": 3072 * MIB})
        self.assertEqual(pbs.verify_data(LOG), {"drive-scsi2.img.fidx": 2048 * MIB})  # the one through
        self.assertEqual(pbs.verify_data(["t: verify group store-a:vm/100 (3 snapshots)"]), {})

    GROUP_LOG = (
        "t: verify group store-a:vm/100 (3 snapshots)",
        *LOG,
        "t:   verified 100.00/3072.00 MiB in 10.00 seconds, speed 10.00/307.20 MiB/s (2 errors)",
        "t: verify store-a:vm/100/2026-12-16T18:39:06Z",
        "t:   check drive-scsi2.img.fidx",
        "t:   verified 1.00/8.00 MiB in 1.00 seconds, speed 1.00/8.00 MiB/s (0 errors)",
        "t: SKIPPED: verify store-a:vm/100/2026-12-15T18:39:06Z (recently verified)",
    )

    def test_an_ended_verify_keeps_what_it_read_volume_by_volume(self):
        result = pbs.verify_result(self.GROUP_LOG)
        self.assertEqual(result["snapshot_time"], int(datetime(2026, 12, 17, 18, 39, 6, tzinfo=UTC).timestamp()))
        self.assertEqual(
            [(v["name"], v["bytes"], v["read_bytes"], v["seconds"], v["errors"]) for v in result["volumes"]],
            [("drive-scsi2.img.fidx", 2048 * MIB, 1024 * MIB, 100.0, 0), ("drive-scsi1.img.fidx", 3072 * MIB, 100 * MIB, 10.0, 2)],
        )  # fmt: skip
        self.assertEqual(result["more"], {"count": 1, "read_bytes": MIB, "seconds": 1.0, "errors": 0})
        self.assertNotIn("more", pbs.verify_result(LOG))  # one snapshot, its second volume not through
        self.assertEqual(pbs.verify_result(["t: verify group store-a:vm/100 (3 snapshots)"]), {})

    def test_the_tooltip_of_an_ended_verify_says_what_the_running_one_said(self):
        from app.i18n import set_language

        set_language("en")
        self.addCleanup(set_language, "de")
        lines = activity.verify_done_lines(pbs.verify_result(self.GROUP_LOG) | {"sizes": SIZES})
        self.assertEqual(lines[0], "Snapshot: 17.12.2026 19:39")
        self.assertEqual(lines[1], "Total: ⟦100 bad⟧ 6 GiB · 5 GiB")  # size, then data: as the columns below
        self.assertTrue(lines[2].startswith("Pace: "), lines[2])
        self.assertIn("2", lines[3])  # the errors
        self.assertEqual(lines[4], "after it: ⟦100 ok⟧ 1 snapshot verified · 1 MiB read")
        rows = {x.split(":")[0]: x for x in lines if x.startswith("scsi")}
        self.assertEqual(rows["scsi2"], "scsi2: ⟦100 ok⟧ 2 GiB · 2 GiB · 2 min · 20 MiB/s")
        self.assertIn("⟦100 bad⟧ 4 GiB · 3 GiB", rows["scsi1"])
        self.assertTrue(rows["scsi1"].endswith("2 errors"), rows["scsi1"])

    def test_a_volume_read_in_seconds_says_seconds(self):
        self.assertEqual(
            [activity._took(x) for x in (0.06, 1.0, 42.7, 59.4, 59.6, 100.0, 3700.0)],
            ["< 1 s", "1 s", "42 s", "59 s", "1 min", "2 min", "1 h 02 min"],
        )
        result = {"volumes": [{"name": "drive-scsi1.img.fidx", "bytes": 140 * MIB, "read_bytes": MIB, "seconds": 0.06,
                               "rate": 2253 * MIB, "read_rate": 16 * MIB, "errors": 0}]}  # fmt: skip
        self.assertIn("· < 1 s ·", activity.verify_done_lines(result)[-1])  # was "1 min": 140 MiB at 2.2 GiB/s

    def test_an_earlier_verify_shows_the_data_that_was_kept_of_it(self):
        from app.i18n import set_language

        set_language("en")
        self.addCleanup(set_language, "de")
        lines = activity.verify_done_lines(None, {"drive-scsi1.img.fidx": 3072 * MIB, "drive-scsi0.img.fidx": 0})
        self.assertEqual(lines[0], "Total: ⟦100 ok⟧ ? · 3 GiB")  # no size, time or pace was kept: none is claimed
        self.assertEqual(lines[-1], "scsi1: ⟦100 ok⟧ ? · 3 GiB")
        self.assertFalse(any(x.startswith(("Pace", "Errors")) for x in lines))
        self.assertEqual(activity.verify_done_lines(None, None), [])
        self.assertEqual(activity.verify_done_lines({}, {}), [])

    def test_the_columns_are_named_and_every_row_has_both(self):
        lines, rows = self.rows(data=HELD)
        at = lines.index("§ Volumes · 1 von 3 geprüft")
        self.assertEqual(lines[at + 1], "⟦head⟧ Größe · Daten")
        self.assertTrue(rows["scsi2"].startswith("scsi2: ⟦100 ok⟧ 2 GiB · 2 GiB · "))  # measured: no "about"
        self.assertTrue(rows["scsi1"].startswith("scsi1: ⟦66 run⟧ 4 GiB · ≈ 3 GiB · ≈ 66 % · bis ≈ "))
        self.assertTrue(rows["scsi0"].startswith("scsi0: ⟦0⟧ 1 GiB · ≈ 512 MiB · offen · ≈ "))

    def test_share_and_end_go_by_the_data_not_by_the_size(self):
        view = activity.verify_volumes(pbs.verify_volumes(LOG) | {"sizes": SIZES, "data": HELD}, NOW)
        self.assertFalse(view["bound"])
        self.assertEqual(view["bytes_total"], (2048 + 3072 + 512) * MIB)  # read, and to be read
        running = view["volumes"][1]
        self.assertEqual((running["size"], running["data"], running["bytes"]), (4096 * MIB, 3072 * MIB, 3072 * MIB))
        # 1024 MiB of scsi1 and 512 MiB of scsi0 left at 20.48 MiB/s
        self.assertEqual(view["eta"], NOW + timedelta(seconds=1536 / 20.48))

    def test_without_a_figure_of_its_data_a_volume_says_what_was_read_and_the_latest_end(self):
        lines, rows = self.rows()
        self.assertRegex(rows["scsi1"], r"^scsi1: ⟦\? run⟧ 4 GiB · \? · ≈ 2 GiB gelesen · spätestens \d\d:\d\d$")
        self.assertRegex(rows["scsi0"], r"^scsi0: ⟦0⟧ 1 GiB · \? · offen · ≤ ")
        self.assertIn("Gesamt: ⟦? run⟧ ≈ 4 GiB gelesen · höchstens 7 GiB", lines)
        self.assertTrue(any(x.startswith("Fertig: spätestens ") for x in lines), lines)
        view = activity.verify_volumes(pbs.verify_volumes(LOG) | {"sizes": SIZES}, NOW)
        self.assertTrue(view["bound"])
        self.assertEqual(view["percent"], 57)  # the ring keeps its share: the least that is done

    def test_one_volume_without_a_figure_makes_the_whole_a_latest_end(self):
        lines, rows = self.rows(data={"drive-scsi1.img.fidx": 3072 * MIB})
        self.assertIn("≈ 66 %", rows["scsi1"])
        self.assertIn(" · ? · offen · ≤ ", rows["scsi0"])
        self.assertTrue(any(x.startswith("Fertig: spätestens ") for x in lines), lines)

    def test_a_figure_larger_than_the_volume_is_cut_to_its_size(self):
        view = activity.verify_volumes(
            pbs.verify_volumes(LOG) | {"sizes": SIZES, "data": {"drive-scsi0.img.fidx": 9999 * MIB}}, NOW
        )
        self.assertEqual(view["volumes"][2]["data"], 1024 * MIB)

    def test_the_last_verifys_figures_say_nothing_about_a_later_snapshot_of_the_task(self):
        history = [{"snapshot_time": 1795000000, "read_bytes": MIB, "bytes": MIB, "seconds": 60.0, "errors": 0}]
        progress = pbs.verify_volumes(LOG) | {"sizes": SIZES, "data": HELD, "history": history}
        view = activity.verify_volumes(progress, NOW)
        self.assertIsNone(view["volumes"][1]["data"])
        self.assertTrue(view["bound"])

    def test_a_groups_first_snapshot_says_latest_end_too(self):
        progress = pbs.verify_volumes(LOG) | {"sizes": SIZES, "unit": "snapshots", "done": 0, "total": 3}
        progress |= {"percent": 0.0, "checked": {"done": 0, "total": 3, "skipped": 0, "each": 60.0}}
        lines = activity.verify_volume_lines(progress, NOW, NOW - timedelta(hours=1))
        self.assertTrue(any(x.startswith("Fertig: spätestens ") for x in lines), lines)
        known = activity.verify_volume_lines(progress | {"data": HELD}, NOW, NOW - timedelta(hours=1))
        self.assertTrue(any(x.startswith("Fertig: ≈ ") for x in known), known)


class LastVerifyDataTest(unittest.TestCase):
    """The data figures of a running verify's volumes: stored with the group's last verify, else read once
    from that task's log and stored then."""

    def setUp(self):
        from app.services import pbs_activity

        self.mod = pbs_activity
        pbs_activity._verify_known.clear()
        self.addCleanup(pbs_activity._verify_known.clear)

    def look(self, before, read=None):
        from unittest import mock

        from app import db
        from app.services.conductor import task_log

        kept: list = []
        with (
            mock.patch.object(db, "verify_before", return_value=before, create=True),
            mock.patch.object(
                db, "note_own_task_verify_data", side_effect=lambda i, d: kept.append((i, d)), create=True
            ),
            mock.patch.object(task_log, "verify_data", return_value=read) as asked,
        ):
            found = self.mod._verify_data({"id": 1}, {"upid": "UPID:now"})
            again = self.mod._verify_data({"id": 1}, {"upid": "UPID:now"})
        self.assertEqual(found, again)
        return found, kept, asked.call_count

    def test_stored_figures_are_used_without_a_read(self):
        found, kept, reads = self.look({"id": 7, "upid": "UPID:old", "data": {"a.fidx": 5, "empty.fidx": 0}})
        self.assertEqual((found, kept, reads), ({"a.fidx": 5}, [], 0))

    def test_a_task_from_before_is_read_once_and_its_figures_kept(self):
        found, kept, reads = self.look({"id": 7, "upid": "UPID:old", "data": None}, read={"a.fidx": 5})
        self.assertEqual((found, kept, reads), ({"a.fidx": 5}, [(7, {"a.fidx": 5})], 1))

    def test_an_unreadable_log_keeps_nothing_and_no_verify_before_asks_nothing(self):
        found, kept, reads = self.look({"id": 7, "upid": "UPID:old", "data": None}, read=None)
        self.assertEqual((found, kept, reads), ({}, [], 1))
        self.mod._verify_known.clear()
        found, kept, reads = self.look(None)
        self.assertEqual((found, kept, reads), ({}, [], 0))
