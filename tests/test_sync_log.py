"""The parser of a running PBS sync job's task log: which group is in flight and
which of its archives are done, running or not yet started."""

import unittest

from app.services.sync_log import SyncNow, parse

LOG = """\
Starting datastore sync job 'pbs-frankfurt:nas-a:nas-off:site-a:s-7de8551b-16a1'
sync datastore 'nas-off' from 'pbs-frankfurt/nas-a'
----
Syncing datastore 'nas-a', root namespace into datastore 'nas-off', namespace 'site-a'
Found 25 groups to sync (out of 26 total)
[vm/103]: vm/103: skipped: 2 snapshot(s) (2026-11-14T22:00:08Z .. 2026-11-15T22:00:01Z) - older than the newest snapshot present on sync target
[vm/103]: vm/103: skipped: 3 snapshot(s) (2026-11-17T19:15:08Z .. 2026-11-19T19:15:11Z) - due to transfer-last
[vm/103]: re-sync snapshot 2026-11-16T22:00:06Z
[vm/103]: 2026-11-16T22:00:06Z: no data changes
[vm/103]: percentage done: 2.00% (0/25 groups, 1/2 snapshots in group #1)
[vm/103]: 2026-11-20T19:15:01Z: start sync
[vm/103]: 2026-11-20T19:15:01Z/qemu-server.conf.blob: sync archive
[vm/103]: 2026-11-20T19:15:01Z/drive-scsi4.img.fidx: sync archive
[vm/103]: 2026-11-20T19:15:01Z/drive-scsi4.img.fidx: downloaded 22.703 GiB (50.481 MiB/s)
[vm/103]: 2026-11-20T19:15:01Z/drive-scsi3.img.fidx: sync archive
[vm/103]: 2026-11-20T19:15:01Z/drive-scsi3.img.fidx: downloaded 7.519 GiB (52.235 MiB/s)
[vm/103]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: sync archive
[vm/103]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: downloaded 22.419 GiB (53.319 MiB/s)
[vm/103]: Snapshot vm/103/2026-11-20T19:15:01Z: got backup log file client.log.blob
[vm/103]: 2026-11-20T19:15:01Z: sync done
[vm/103]: percentage done: 4.00% (1/25 groups)
[vm/112]: vm/112: skipped: 1 snapshot(s) (2026-11-15T22:00:01Z .. 2026-11-15T22:00:01Z) - due to transfer-last
[vm/112]: 2026-11-20T19:20:01Z: start sync
[vm/112]: 2026-11-20T19:20:01Z/drive-scsi0.img.fidx: sync archive
"""


def lines(text=LOG):
    return text.splitlines()


class Parse(unittest.TestCase):
    def test_a_group_in_flight_with_a_running_archive(self):
        now = parse(lines())
        self.assertEqual(now.group, "vm/112")
        self.assertEqual(now.snapshot, "2026-11-20T19:20:01Z")
        self.assertEqual(now.archives_done, {})
        self.assertEqual(now.archive_running, "drive-scsi0.img.fidx")
        self.assertEqual((now.groups_done, now.groups_total, now.percent), (1, 25, 4.0))
        self.assertTrue(now.complete)

    def test_cut_at_every_line_of_one_group(self):
        first = lines().index("[vm/103]: 2026-11-20T19:15:01Z: start sync")
        done = lines().index("[vm/103]: 2026-11-20T19:15:01Z: sync done")
        expected = {
            first: ({}, None),
            first + 1: ({}, None),  # the config blob is no volume
            first + 2: ({}, "drive-scsi4.img.fidx"),
            first + 3: ({"drive-scsi4.img.fidx": ("22.703 GiB", "50.481 MiB/s")}, None),
            first + 4: ({"drive-scsi4.img.fidx": ("22.703 GiB", "50.481 MiB/s")}, "drive-scsi3.img.fidx"),
        }
        for cut, (archives, running) in expected.items():
            now = parse(lines()[: cut + 1])
            self.assertEqual(now.group, "vm/103", cut)
            self.assertEqual(now.snapshot, "2026-11-20T19:15:01Z", cut)
            self.assertEqual(now.archives_done, archives, cut)
            self.assertEqual(now.archive_running, running, cut)
        # Nothing in flight once the snapshot is done: the next group has not started either.
        for cut in range(done, done + 3):
            self.assertIsNone(parse(lines()[: cut + 1]), cut)

    def test_all_three_volumes_done_before_the_snapshot_closes(self):
        cut = lines().index("[vm/103]: 2026-11-20T19:15:01Z: sync done")
        now = parse(lines()[:cut])
        self.assertEqual(
            sorted(now.archives_done), ["drive-scsi0.img.fidx", "drive-scsi3.img.fidx", "drive-scsi4.img.fidx"]
        )
        self.assertIsNone(now.archive_running)
        self.assertEqual(now.archives_done["drive-scsi0.img.fidx"], ("22.419 GiB", "53.319 MiB/s"))

    def test_resync_without_data_changes_is_not_a_sync_in_flight(self):
        head = lines()[: lines().index("[vm/103]: percentage done: 2.00% (0/25 groups, 1/2 snapshots in group #1)")]
        self.assertIsNone(parse(head))

    def test_finished_job_and_empty_log_have_nothing_in_flight(self):
        self.assertIsNone(parse(lines()[: lines().index("[vm/112]: 2026-11-20T19:20:01Z: start sync")]))
        self.assertIsNone(parse([]))

    def test_garbage_is_ignored_never_an_error(self):
        junk = [
            "",
            "   ",
            "[",
            "[]: x",
            "[vm/9]: ",
            "[vm/9]: 20x: start sync",
            "percentage done: nope",
            "\x00\xff",
            "[vm/9]",
        ]
        self.assertIsNone(parse(junk))
        now = parse(junk + lines()[-2:] + junk)
        self.assertEqual(now.group, "vm/112")

    def test_a_tail_that_misses_the_start_is_marked_incomplete(self):
        tail = [
            "[ct/200]: 2026-11-20T19:15:01Z/root.pxar.didx: sync archive",
            "[ct/200]: 2026-11-20T19:15:01Z/root.pxar.didx: downloaded 1.5 GiB (40 MiB/s)",
            "[ct/200]: 2026-11-20T19:15:01Z/catalog.pcat1.didx: sync archive",
        ]
        now = parse(tail)
        self.assertEqual((now.group, now.complete), ("ct/200", False))
        self.assertEqual(now.archives_done, {"root.pxar.didx": ("1.5 GiB", "40 MiB/s")})
        self.assertIsNone(now.archive_running)  # the catalog is no volume

    def test_container_and_host_groups(self):
        text = [
            "[ct/200]: 2026-11-20T19:15:01Z: start sync",
            "[ct/200]: 2026-11-20T19:15:01Z/root.mpxar.didx: sync archive",
        ]
        self.assertEqual(parse(text).group, "ct/200")
        self.assertEqual(parse(["[host/pve-berlin]: 2026-11-20T19:15:01Z: start sync"]).group, "host/pve-berlin")

    def test_source_namespace_from_the_header_when_the_log_has_it(self):
        self.assertEqual(parse(lines()).source_ns, "")
        nested = [
            "Syncing datastore 'nas-a', namespace 'site-a/sub' into datastore 'nas-off', namespace 'x/sub'",
            "[vm/5]: 2026-11-20T19:15:01Z: start sync",
        ]
        self.assertEqual(parse(nested).source_ns, "site-a/sub")
        self.assertIsNone(parse(nested[1:]).source_ns)

    def test_a_nested_prefix_still_names_the_group(self):
        now = parse(["[site-a/sub/vm/5]: 2026-11-20T19:15:01Z: start sync"])
        self.assertEqual(now.group, "vm/5")

    def test_result_is_a_plain_value(self):
        self.assertIsInstance(parse(lines()), SyncNow)


if __name__ == "__main__":
    unittest.main()
