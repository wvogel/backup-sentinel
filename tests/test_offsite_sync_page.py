"""A guest that is being synced offsite right now: the poll's payload, the rendered row and the
expanded row's volume states. DB-gated like the other cluster page tests; no PBS is asked (the two
read calls are replaced), and no module of the feature may write to a PBS."""

import ast
import os
import re
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_page_fixture import ADMIN, VIEWER, ClusterPageCase

from app import db
from app.services import offsite_sync, pbs
from app.web import offsite_view, routes_clusters


def setUpModule() -> None:
    db.init_db()


ROOT = Path(__file__).resolve().parents[1]

LOG = """\
Starting datastore sync job 'r:store-a:store-c::s-1'
Syncing datastore 'store-a', root namespace into datastore 'store-c', root namespace
Found 4 groups to sync (out of 4 total)
[vm/100]: 2026-11-20T19:15:01Z: start sync
[vm/100]: 2026-11-20T19:15:01Z/qemu-server.conf.blob: sync archive
[vm/100]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: sync archive
[vm/100]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: downloaded 22.703 GiB (50.481 MiB/s)
[vm/100]: 2026-11-20T19:15:01Z/drive-scsi1.img.fidx: sync archive
[vm/100]: percentage done: 25.00% (0/4 groups, 1/2 snapshots in group #1)
""".splitlines()


class OffsiteSyncPage(ClusterPageCase):
    def setUp(self) -> None:
        super().setUp()
        offsite_sync.clear()
        self.addCleanup(offsite_sync.clear)
        with db.connect() as conn, conn.cursor() as cur:
            for dev, ordinal in (("scsi0", 0), ("scsi1", 1), ("scsi2", 2)):
                cur.execute(
                    "INSERT INTO vm_disks (vm_id, ordinal, dev, storage, size_bytes, in_backup)"
                    " VALUES (%s, %s, %s, 'local-lvm', 1073741824, %s)",
                    (self.ids[100], ordinal, dev, dev != "scsi2"),  # scsi2 is left out of backups
                )
            conn.commit()
        # The pulling PBS (pbs-c) with its pull job from pbs-a/store-a.
        db.upsert_pbs_connection(
            self.cid,
            {"name": "pbs-c", "api_url": "https://pbs-c.example.de:8007", "api_token_id": "t", "api_token_secret": "s"},
        )
        conns = {c["name"]: c["id"] for c in db.list_pbs_connections()}
        self.puller = conns["pbs-c"]
        self.job = {
            "job_id": "s-1", "direction": "pull", "store": "store-c", "ns": "", "remote_name": "r",
            "remote_host": "pbs-a.example.de:8007", "remote_fingerprint": "", "remote_store": "store-a",
            "remote_ns": "", "remote_pbs_id": conns["pbs-a"], "schedule": "", "last_run_state": "",
        }  # fmt: skip
        db.replace_pbs_sync_jobs(self.puller, [self.job])
        self.jobs = [{"upid": "UPID:pbs-c:1", "job_id": "s-1", "started": None}]
        self.log = list(LOG)
        self.reads: list[tuple] = []

        self.clock = 1000.0

        def window(conn, upid, *, before, lines, timeout=5.0):
            self.reads.append((upid, before))
            end = len(self.log) if before is None else min(before, len(self.log))
            start = max(0, end - lines)
            return list(self.log[start:end]), start, False

        for obj, name, fn in (
            (offsite_sync, "_run", lambda fn, *args: fn(*args)),  # the background read, at once
            (offsite_sync, "_now", lambda: self.clock),
            (pbs, "fetch_running_sync_jobs", lambda conn, timeout=5.0: list(self.jobs)),
            (pbs, "task_log_window", window),
            (routes_clusters, "running_backup_progress_cached", lambda cluster, nodes: ({}, True)),
        ):
            p = mock.patch.object(obj, name, new=fn)
            p.start()
            self.addCleanup(p.stop)

    def status(self, headers=ADMIN, advance=21.0) -> dict:
        self.clock += advance  # past the throttle of the PBS reads (20 s)
        response = self.client.get("/api/clusters/a/sync-status?since=999999", headers=headers)
        self.assertEqual(response.status_code, 200)
        routes_clusters._sync_status_cache.clear()
        return response.json()

    # --- the poll's payload ------------------------------------------------------------

    def test_the_payload_names_the_guest_and_the_state_of_each_volume(self):
        info = self.status()["offsite_sync"]["100"]
        self.assertEqual(info["label"], "Offsite sync running")
        self.assertIn("snapshot 20.11. 20:15", info["tip"])  # 19:15 UTC is 20:15 local
        self.assertIn("volume 2 of 2", info["tip"])
        self.assertIn("job 25 %", info["tip"])
        self.assertIn("pbs-c | store-c", info["since"])
        states = [(v["key"], v["state"], v["text"]) for v in info["volumes"]]
        self.assertEqual(states, [("scsi1", "running", "offsite running"), ("scsi0", "done", "offsite ✓")])
        self.assertEqual(info["volumes"][-1]["tip"], "Copied offsite: 22.703 GiB · 50.481 MiB/s")

    def test_a_pending_volume_is_listed_and_a_disk_left_out_of_backups_is_not(self):
        self.log[:] = [line for line in LOG if "scsi1" not in line]
        states = [(v["key"], v["state"]) for v in self.status()["offsite_sync"]["100"]["volumes"]]
        self.assertEqual(states, [("scsi1", "pending"), ("scsi0", "done")])

    def test_other_guests_are_not_in_the_payload(self):
        self.assertEqual(list(self.status()["offsite_sync"]), ["100"])

    def test_nothing_in_flight_nothing_in_the_payload(self):
        self.log[:] = LOG[:3]
        self.assertEqual(self.status()["offsite_sync"], {})
        self.jobs.clear()
        offsite_sync.clear()
        self.assertEqual(self.status()["offsite_sync"], {})

    def test_a_guest_gone_from_the_cluster_is_marked_while_its_last_backup_is_pulled(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET missing_since = now() WHERE id = %s", (self.ids[100],))
            cur.execute(
                "INSERT INTO backup_events"
                " (vm_id, started_at, finished_at, size_bytes, status, source, storages, locations)"
                " VALUES (%s, now() - interval '1 day', now() - interval '23 hours', 5368709120, 'ok', 'pbs', %s, %s)",
                (self.ids[100], ["pbs-a"], ["pbs:pbs-a/store-a"]),
            )
            conn.commit()
        rows = {r["vmid"]: r for r in db.vm_governance_rows(self.cid)}
        self.assertTrue(rows[100]["vm_gone"])  # still listed: its backups are there
        self.assertEqual(list(self.status()["offsite_sync"]), ["100"])

    def test_the_expanded_row_of_a_gone_guest_keeps_its_volumes_with_sizes_but_no_restore_settings(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET missing_since = now() WHERE id = %s", (self.ids[100],))
            cur.execute(
                "INSERT INTO backup_events"
                " (vm_id, started_at, finished_at, size_bytes, status, source, storages, locations)"
                " VALUES (%s, now() - interval '1 day', now() - interval '23 hours', 5368709120, 'ok', 'pbs', %s, %s)",
                (self.ids[100], ["pbs-a"], ["pbs:pbs-a/store-a"]),
            )
            conn.commit()
        row = self.row(self.page(ADMIN), 100)
        self.assertIn("vm-gone-row", row)
        self.assertIn('<div class="vm-disks">', row)
        self.assertIn("scsi0", row.split('<div class="vm-disks">')[1])
        self.assertNotIn("vm-restore-settings", row)

    def test_a_group_of_another_datastore_is_not_matched(self):
        db.replace_pbs_sync_jobs(self.puller, [{**self.job, "remote_store": "store-x"}])
        self.assertEqual(self.status()["offsite_sync"], {})

    def test_a_pbs_that_does_not_answer_leaves_the_rest_of_the_poll_intact(self):
        def broken(conn, timeout=5.0):
            raise pbs.PBSSyncError("timeout")

        with mock.patch.object(pbs, "fetch_running_sync_jobs", new=broken):
            data = self.status()
        self.assertEqual(data["offsite_sync"], {})
        self.assertIn("backup_progress", data)

    def test_a_pbs_is_read_at_most_every_20_seconds(self):
        self.status()
        windows = lambda: [r for r in self.reads if r[1] is None]  # noqa: E731
        self.assertEqual(len(windows()), 1)
        self.status(advance=5.0)
        self.status(advance=5.0)
        self.assertEqual(len(windows()), 1)
        self.status(advance=11.0)
        self.assertEqual(len(windows()), 2)

    def test_an_older_part_of_the_log_is_read_when_the_start_is_missing(self):
        with mock.patch.object(offsite_sync, "_WINDOW", 5):
            info = self.status()["offsite_sync"]["100"]
        windows = [r for r in self.reads if r[1] != 40]
        self.assertEqual(windows, [("UPID:pbs-c:1", None), ("UPID:pbs-c:1", len(LOG) - 5)])
        self.assertEqual(info["volumes"][-1]["state"], "done")

    def test_a_poll_never_waits_for_a_pbs_and_asks_none_in_the_request(self):
        import threading

        release = threading.Event()
        called = []

        def run_later(fn, *args):  # the background thread: here it blocks "in the PBS"
            called.append(threading.Thread(target=lambda: (release.wait(5), fn(*args)), daemon=True))
            called[-1].start()

        with mock.patch.object(offsite_sync, "_run", new=run_later):
            data = self.status()
            self.assertEqual(data["offsite_sync"], {})
            self.assertTrue(data["offsite_pending"])  # asks to be polled again soon
            self.assertEqual(self.reads, [])  # no PBS read in the request
            data = self.status(advance=30.0)  # one read is still running: no second one, still instant
            self.assertEqual(len(called), 1)
        release.set()
        called[0].join(5)
        self.assertEqual(list(self.status()["offsite_sync"]), ["100"])

    def test_after_a_quiet_spell_the_first_poll_asks_to_come_back_soon(self):
        # Seen live: nobody polled for some minutes, the last good read was too old to show, and the first poll
        # answered "nothing runs, not pending" - the page then waited two minutes for its next poll.
        self.assertEqual(list(self.status()["offsite_sync"]), ["100"])
        with mock.patch.object(offsite_sync, "_run", new=lambda fn, *args: None):  # the read has not answered yet
            data = self.status(advance=400.0)
        self.assertEqual(data["offsite_sync"], {})
        self.assertTrue(data["offsite_pending"])

    def test_the_poll_keeps_the_pace_while_an_own_pull_runs(self):
        own = {"kind": "sync", "src_host": "pbs-a.example.de", "src_store": "store-a"}
        self.jobs = []
        self.assertFalse(self.status()["offsite_watch"])
        with mock.patch.object(db, "open_own_tasks", new=lambda: [own]):
            self.assertTrue(self.status()["offsite_watch"])

    def test_only_the_pbs_that_pull_from_this_clusters_stores_are_read(self):
        db.replace_pbs_sync_jobs(self.puller, [{**self.job, "remote_store": "store-x"}])
        self.status()
        self.assertEqual(self.reads, [])

    def test_a_pbs_that_stops_answering_ages_the_marker_out_after_150_seconds(self):
        self.assertEqual(list(self.status()["offsite_sync"]), ["100"])

        def broken(conn, timeout=5.0):
            raise pbs.PBSSyncError("down")

        with mock.patch.object(pbs, "fetch_running_sync_jobs", new=broken):
            for _ in range(3):  # failed tries do not renew what the last good read found
                self.assertEqual(list(self.status(advance=40.0)["offsite_sync"]), ["100"])
            self.assertEqual(self.status(advance=40.0)["offsite_sync"], {})  # >150 s since the last good read
            self.assertEqual(self.status(advance=40.0)["offsite_sync"], {})

    def test_an_unreadable_log_claims_nothing(self):
        def broken(conn, upid, *, before, lines, timeout=5.0):
            raise pbs.PBSSyncError("log")

        with mock.patch.object(pbs, "task_log_window", new=broken):
            self.assertEqual(self.status()["offsite_sync"], {})

    def test_two_groups_at_once_mark_two_guests(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vm_disks (vm_id, ordinal, dev, storage, size_bytes) VALUES (%s, 0, 'scsi0', 's', 1)",
                (self.ids[101],),
            )
            conn.commit()
        self.log[:] = [
            "[vm/100]: 2026-11-20T19:15:01Z: start sync",
            "[vm/101]: 2026-11-20T19:15:02Z: start sync",
            "[vm/100]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: sync archive",
            "[vm/101]: 2026-11-20T19:15:02Z/drive-scsi0.img.fidx: sync archive",
            "[vm/100]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: downloaded 1 GiB (9 MiB/s)",
        ]
        info = self.status()["offsite_sync"]
        self.assertEqual(sorted(info), ["100", "101"])
        self.assertEqual(info["101"]["volumes"][0]["state"], "running")
        html = self.page(ADMIN)
        self.assertIn("is-offsite-sync", self.row(html, 100))
        self.assertIn("is-offsite-sync", self.row(html, 101))

    # --- namespaces: the group of a sibling namespace is not marked -----------------------

    def _guest_in_namespace(self, ns):
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": s, "server": "pbs-a.example.de", "fingerprint": "x", "datastore": d, "namespace": ns}
             for s, d in (("pbs-a", "store-a"), ("pbs-b", "store-b"))],
        )  # fmt: skip

    def test_a_guest_in_a_sibling_namespace_is_not_marked_without_a_header(self):
        self._guest_in_namespace("site-b")  # the job copies the root namespace of store-a
        self.assertEqual(self.status()["offsite_sync"], {})

    def test_the_header_before_the_group_names_its_namespace(self):
        self._guest_in_namespace("site-b")
        self.log[:] = [
            "Syncing datastore 'store-a', namespace 'site-b' into datastore 'store-c', namespace 'site-b'",
            *LOG[3:],
        ]
        self.assertEqual(list(self.status()["offsite_sync"]), ["100"])
        self.log[0] = "Syncing datastore 'store-a', namespace 'site-c' into datastore 'store-c', namespace 'site-c'"
        self.assertEqual(self.status()["offsite_sync"], {})

    def test_a_header_outside_the_window_is_not_guessed_from_the_head_of_the_log(self):
        """A recursive job prints a header per namespace: the group's own header may lie before the window."""
        self._guest_in_namespace("x")
        self.log[:] = [
            "Syncing datastore 'store-a', namespace 'x' into datastore 'store-c', namespace 'x'",
            "Syncing datastore 'store-a', namespace 'y' into datastore 'store-c', namespace 'y'",
            "[vm/100]: 2026-11-20T19:15:01Z: start sync",
            "[vm/100]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: sync archive",
        ]
        with mock.patch.object(offsite_sync, "_WINDOW", 2), mock.patch.object(offsite_sync, "_MAX_READS", 1):
            self.assertEqual(self.status()["offsite_sync"], {})  # vm/100 of namespace x is not marked

    def test_one_pbs_does_not_forget_the_warnings_of_another(self):
        offsite_sync._warned.add((2, "UPID:b"))
        with mock.patch.object(pbs, "fetch_running_sync_jobs", new=lambda conn, timeout=5.0: []):
            offsite_sync._refresh({"id": 1, "name": "a"})
        self.assertIn((2, "UPID:b"), offsite_sync._warned)

    def test_the_page_load_limit_counts_from_the_oldest_good_read(self):
        self.status()
        self.status(advance=10.0)  # the cached result is recomputed, from the same read
        self.clock += 36.0  # 46 s after the read, 36 s after the computation
        self.assertIsNone(offsite_sync.peek(self.cid))
        self.clock -= 10.0
        self.assertIsNotNone(offsite_sync.peek(self.cid))

    def test_a_group_with_an_open_archive_stays_in_flight_however_long_it_is_quiet(self):
        """`sync archive` is logged at the start of a volume, `downloaded` at its end: a multi-hour volume is quiet."""
        self.log[:] = [
            "[vm/100]: 2026-11-20T19:15:01Z: start sync",
            "[vm/101]: 2026-11-20T19:15:02Z: start sync",
            "[vm/100]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: sync archive",
            "[vm/100]: 2026-11-20T19:15:01Z/drive-scsi0.img.fidx: downloaded 1 GiB (9 MiB/s)",
            "[vm/100]: 2026-11-20T19:15:01Z/drive-scsi1.img.fidx: sync archive",
            "[vm/101]: 2026-11-20T19:15:02Z/drive-scsi0.img.fidx: sync archive",
        ]
        self.assertEqual(sorted(self.status(advance=0.0)["offsite_sync"]), ["100", "101"])
        for n in range(2, 8):  # vm/101 progresses for 6 hours, vm/100 writes nothing
            self.log.append(f"[vm/101]: 2026-11-20T19:15:02Z/drive-scsi{n}.img.fidx: sync archive")
            self.log.append(f"[vm/101]: 2026-11-20T19:15:02Z/drive-scsi{n}.img.fidx: downloaded 1 GiB (9 MiB/s)")
            data = self.status(advance=3600.0)["offsite_sync"]
        self.assertEqual(sorted(data), ["100", "101"])
        first = data["100"]["volumes"]
        self.assertEqual(
            [(v["key"], v["state"]) for v in first if v["key"] in ("scsi0", "scsi1")],
            [("scsi1", "running"), ("scsi0", "done")],
        )

    def test_the_stored_job_state_makes_the_page_poll_at_the_running_pace(self):
        from datetime import UTC, datetime

        html = self.page(ADMIN)
        self.assertNotIn("data-offsite-watch", html)
        db.replace_pbs_sync_jobs(
            self.puller, [{**self.job, "running_since": datetime.now(UTC), "running_upid": "UPID:x"}]
        )
        self.assertIn('data-offsite-watch="1"', self.page(ADMIN))
        self.assertIs(self.status()["offsite_watch"], True)

    def test_the_log_as_the_pbs_api_returns_it_marks_the_guest_with_the_real_numbers(self):
        """Every line behind a timestamp, ten volumes, a 574 GiB volume done after hours, scsi1 running."""
        from tests.test_sync_log import API_LOG

        with db.connect() as conn, conn.cursor() as cur:
            for n in range(3, 10):
                cur.execute(
                    "INSERT INTO vm_disks (vm_id, ordinal, dev, storage, size_bytes) VALUES (%s, %s, %s, 's', 1)",
                    (self.ids[100], n, f"scsi{n}"),
                )
            cur.execute(
                "UPDATE vm_disks SET in_backup = TRUE WHERE vm_id = %s", (self.ids[100],)
            )  # scsi2 too: ten volumes
            conn.commit()
        self.log[:] = [line.replace("vm/139", "vm/100") for line in API_LOG]
        info = self.status()["offsite_sync"]["100"]
        self.assertEqual(info["tag"], "Offsite sync · volume 9/10")
        states = {v["key"]: v["state"] for v in info["volumes"]}
        self.assertEqual([k for k, v in states.items() if v == "pending"], ["scsi0"])
        self.assertEqual(states["scsi1"], "running")
        self.assertEqual(sum(v == "done" for v in states.values()), 8)
        self.assertIn("28.11. 07:22", info["since"])  # the group's own start, not the job's
        done = next(v for v in info["volumes"] if v["key"] == "scsi9")
        self.assertEqual(done["tip"], "Copied offsite: 574.099 GiB · 58.904 MiB/s · 28.11. 10:08 · took 2 h 46 min")

    def _real_log(self):
        from tests.test_sync_log import API_LOG

        with db.connect() as conn, conn.cursor() as cur:
            for n in range(3, 10):
                cur.execute(
                    "INSERT INTO vm_disks (vm_id, ordinal, dev, storage, size_bytes) VALUES (%s, %s, %s, 's', 1)",
                    (self.ids[100], n, f"scsi{n}"),
                )
            cur.execute("UPDATE vm_disks SET in_backup = TRUE WHERE vm_id = %s", (self.ids[100],))
            conn.commit()
        self.log[:] = [line.replace("vm/139", "vm/100") for line in API_LOG]

    def _at(self, text):
        from datetime import datetime

        p = mock.patch.object(offsite_view, "_now", new=lambda: datetime.fromisoformat(text))
        p.start()
        self.addCleanup(p.stop)

    def test_a_running_volume_says_since_when_and_for_how_long(self):
        self._real_log()
        self._at("2026-11-29T10:35:24+01:00")  # 2 h 31 min after the `sync archive` line of scsi1
        info = self.status()["offsite_sync"]["100"]
        running = next(v for v in info["volumes"] if v["key"] == "scsi1")
        self.assertEqual(running["tip"], "Offsite running since 29.11. 08:04 (for 2 h 31 min)")
        self.assertTrue(info["tip"].endswith("volume 9 of 10 since 08:04 (2 h 31 min)"), info["tip"])
        self._at("2026-11-29T10:37:24+01:00")  # refreshed with each poll
        offsite_sync.clear()
        self.assertIn(
            "for 2 h 33 min",
            next(v for v in self.status()["offsite_sync"]["100"]["volumes"] if v["key"] == "scsi1")["tip"],
        )

    def test_the_same_in_german_and_a_day_old_volume(self):
        from app.i18n import set_language

        self._real_log()
        set_language("de")
        self._at("2026-11-30T12:04:24+01:00")
        running = next(v for v in self.status()["offsite_sync"]["100"]["volumes"] if v["key"] == "scsi1")
        self.assertEqual(running["tip"], "Offsite läuft seit 29.11. 08:04 (seit 1 d 4 h)")

    def test_without_timestamps_the_running_volume_falls_back_to_the_guests_since_text(self):
        self.log[:] = [line.split(": ", 1)[1] if "+01:00: " in line[:30] else line for line in LOG]
        info = self.status()["offsite_sync"]["100"]
        running = next(v for v in info["volumes"] if v["state"] == "running")
        self.assertEqual(running["tip"], info["since"])
        self.assertIn("volume 2 of 2, job", info["tip"])

    # --- a container end to end ----------------------------------------------------------

    def test_a_container_is_marked_with_one_root_volume(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE vms SET guest_type = 'lxc' WHERE id = %s", (self.ids[100],))
            conn.commit()
        self.log[:] = [
            "[ct/100]: 2026-11-20T19:15:01Z: start sync",
            "[ct/100]: 2026-11-20T19:15:01Z/root.pxar.didx: sync archive",
            "[ct/100]: 2026-11-20T19:15:01Z/catalog.pcat1.didx: sync archive",
        ]
        info = self.status()["offsite_sync"]["100"]
        self.assertEqual([(v["key"], v["state"]) for v in info["volumes"]], [("root", "running")])
        self.assertIn("is-offsite-sync", self.row(self.page(ADMIN), 100))

    def test_the_same_group_of_another_cluster_is_ambiguous(self):
        db.create_cluster("B", "b", "https://pve-b.example.de:8006", "secret")
        other = db.get_cluster_by_slug("b")["id"]
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind, backup_storages)"
                " VALUES (%s, 'node-b', 100, 'other', 'daily', ARRAY['pbs-x'])",
                (other,),
            )
            conn.commit()
        db.replace_pve_pbs_targets(
            other,
            [
                {
                    "storage_id": "pbs-x",
                    "server": "pbs-a.example.de",
                    "fingerprint": "x",
                    "datastore": "store-a",
                    "namespace": "",
                }
            ],
        )
        info = self.status()["offsite_sync"]["100"]
        self.assertTrue(info["note"])
        # Only what the log says: the volume still to come is not claimed.
        self.assertEqual([(v["key"], v["state"]) for v in info["volumes"]], [("scsi1", "running"), ("scsi0", "done")])
        self.assertNotIn("volume 2 of", info["tip"])

    # --- the rendered row ----------------------------------------------------------------

    def test_the_row_carries_a_marker_with_text_and_aria_label_not_colour_alone(self):
        self.status()
        row = self.row(self.page(ADMIN), 100)
        self.assertIn("is-offsite-sync", row)
        line = re.search(r'<span class="conductor-line offsite-sync-line"[^>]*>.*?</span></span>', row, re.S).group(0)
        self.assertNotIn("hidden", line.split(">")[0])
        self.assertIn("Offsite sync running</span>", line)
        self.assertRegex(
            line, r'role="img" aria-label="Offsite sync running: snapshot 20\.11\. 20:15, volume 2 of 2, job 25 %"'
        )
        mini = re.search(r'<span class="conductor-mini[^"]*is-offsite-sync"[^>]*>', row).group(0)
        self.assertIn('aria-label="', mini)
        self.assertIn("data-offsite=", row)

    def test_the_running_backup_marker_is_untouched_and_other_rows_have_no_sync_marker(self):
        self.status()
        html = self.page(ADMIN)
        other = self.row(html, 101)
        self.assertNotIn("is-offsite-sync", other)
        self.assertIn(' offsite-sync-line" hidden', other)  # present for the poll, but hidden
        self.assertNotIn("offsite-sync-line", html.split("</thead>")[0])

    def test_a_page_load_does_not_ask_a_pbs(self):
        self.page(ADMIN)
        self.assertEqual(self.reads, [])

    def test_every_role_sees_it(self):
        self.status()
        self.assertIn("is-offsite-sync", self.row(self.page(VIEWER), 100))

    def test_a_tag_under_the_name_for_every_role_and_without_a_plan_column(self):
        self.status()
        for headers in (ADMIN, VIEWER):
            row = self.row(self.page(headers), 100)
            tag = re.search(r'<span class="offsite-sync-tag"[^>]*>.*?</span></span>', row, re.S).group(0)
            self.assertIn(">Offsite sync · volume 2/2</span>", tag)
            self.assertIn('aria-label="Offsite sync running: ', tag)
            self.assertLess(row.index("vm-name-cell"), row.index("offsite-sync-tag"))
            self.assertLess(row.index("offsite-sync-tag"), row.index("sparkline-cell"))
        db.set_conductor_cluster(self.cid, mode="off")
        row = self.row(self.page(VIEWER), 100)
        self.assertNotIn("conductor-cell", row)
        self.assertRegex(row, r'<span class="offsite-sync-tag" role="img"')

    def test_the_icon_is_replaced_not_just_tinted_and_the_row_is_not_filled(self):
        self.status()
        row = self.row(self.page(ADMIN), 100)
        self.assertIn('class="offsite-sync-mini-icon"', row)
        self.assertNotIn("is-running", row)  # no backup look on the row
        css = (ROOT / "static" / "style.css").read_text()
        self.assertIn(".conductor-mini.is-offsite-sync svg.conductor-icon { display: none; }", css)

    def test_german_words(self):
        from app.i18n import set_language

        set_language("de")
        info = self.status()["offsite_sync"]["100"]
        self.assertEqual(info["label"], "Offsite-Sync läuft")
        self.assertEqual([v["text"] for v in info["volumes"]], ["offsite läuft", "offsite ✓"])
        self.assertIn("Volume 2 von 2", info["tip"])

    # --- the poll and the expanded row (static checks of the scripts) -----------------

    def test_the_existing_poll_carries_it_and_no_new_loop_exists(self):
        script = (ROOT / "static" / "js" / "backup-progress.js").read_text()
        self.assertIn("BSOffsite.apply(data.offsite_sync", script)
        own = (ROOT / "static" / "js" / "offsite-sync.js").read_text()
        for needle in ("setTimeout", "setInterval", "fetch("):
            self.assertNotIn(needle, own)

    def test_the_volumes_section_of_the_expanded_row_shows_the_states(self):
        history = (ROOT / "static" / "js" / "vm-history.js").read_text()
        self.assertIn('sv.classList.add("vm-section-volumes")', history)
        self.assertIn("BSOffsite.renderVolumes(row)", history)


class NoWriteCall(unittest.TestCase):
    """The scan of the conductor package does not cover these modules: they read a PBS only."""

    FILES: ClassVar[tuple[str, ...]] = (
        "app/services/sync_log.py",
        "app/services/offsite_sync.py",
        "app/web/offsite_view.py",
    )
    BANNED: ClassVar[set[str]] = {
        "api_send",
        "api_upload",
        "api_client",
        "requests",
        "httpx",
        "urllib",
        "socket",
        "subprocess",
    }

    def test_no_module_of_the_feature_can_write(self):
        for name in self.FILES:
            tree = ast.parse((ROOT / name).read_text())
            seen = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    seen |= {a.name.split(".")[0] for a in node.names}
                elif isinstance(node, ast.ImportFrom):
                    seen |= {node.module.split(".")[-1]} | {a.name for a in node.names}
                elif isinstance(node, ast.Name):
                    seen.add(node.id)
                elif isinstance(node, ast.Attribute):
                    seen.add(node.attr)
            self.assertFalse(seen & self.BANNED, f"{name}: {seen & self.BANNED}")

    def test_what_is_asked_of_a_pbs_is_a_get(self):
        source = (ROOT / "app" / "services" / "pbs.py").read_text()
        for name in ("fetch_running_sync_jobs", "task_log_window"):
            body = source[source.index(f"def {name}") :]
            body = body[: body.index("\ndef ")]
            self.assertIn("_pbs_get_payload", body)
            self.assertNotIn("api_send", body)


if __name__ == "__main__":
    unittest.main()


class SpinningArrows(unittest.TestCase):
    """The sync-in-flight arrows turn as a whole: one rotation for the tag, the plan icon and a running volume."""

    CSS = (ROOT / "static" / "style.css").read_text()

    def test_one_keyframes_rule_used_by_all_three_icons_and_no_dash_flow_left(self):
        self.assertEqual(self.CSS.count("@keyframes offsite-spin"), 1)
        self.assertNotIn("offsite-flow", self.CSS)
        rule = re.search(
            r"\.offsite-sync-icon,\s*\.offsite-sync-mini-icon,\s*\.offsite-state-icon \{[^}]*\}", self.CSS
        ).group(0)
        for needle in (
            "animation: offsite-spin 1.6s linear infinite",
            "transform-origin: center",
            "transform-box: fill-box",
            "will-change: transform",
        ):
            self.assertIn(needle, rule)
        self.assertIn("rotate(360deg)", self.CSS)
        self.assertNotIn(
            "stroke-dasharray", self.CSS[self.CSS.index("offsite-spin") - 600 : self.CSS.index("offsite-spin") + 800]
        )
        # Every icon the markup and the script make carries one of those classes.
        macros = (ROOT / "templates" / "_offsite_macros.html").read_text()
        script = (ROOT / "static" / "js" / "offsite-sync.js").read_text()
        self.assertIn('macro icon(cls="offsite-sync-icon")', macros)
        self.assertIn('class="offsite-state-icon"', script)
        self.assertIn('off.icon("offsite-sync-mini-icon")', (ROOT / "templates" / "cluster.html").read_text())
        for source in (macros, script):
            self.assertNotIn("offsite-flow", source)

    def test_reduced_motion_turns_it_off_and_a_hidden_marker_is_not_displayed(self):
        block = self.CSS[self.CSS.index("@media (prefers-reduced-motion: reduce) {\n  .offsite-sync-icon") :]
        self.assertIn("animation: none", block[: block.index("\n}\n")])
        self.assertIn(".offsite-sync-tag[hidden]", self.CSS)
        self.assertIn(".conductor-mini .offsite-sync-mini-icon { display: none; }", self.CSS)
