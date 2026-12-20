import hashlib
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from app.services import pbs

CONN = {"api_url": "https://pbs", "api_token_id": "id", "api_token_secret": "secret"}


class FetchAllPBSBackupsTests(unittest.TestCase):
    def test_failed_datastore_marks_result_incomplete(self) -> None:
        def fake_backups(conn, vmids, cutoff, datastore="", extra_namespaces=(), listing=None):
            if datastore == "broken":
                raise pbs.PBSSyncError("timeout")
            return [{"vmid": 100}]

        with (
            mock.patch.object(pbs, "fetch_pbs_datastores", return_value=(["ok", "broken"], "", True)),
            mock.patch.object(pbs, "fetch_pbs_backups", side_effect=fake_backups),
        ):
            events, _logs, complete = pbs.fetch_all_pbs_backups(CONN, {100})
        self.assertEqual(events, [{"vmid": 100}])
        self.assertFalse(complete)

    def test_datastore_listing_error_is_incomplete(self) -> None:
        with mock.patch.object(pbs, "_pbs_get_json", side_effect=pbs.PBSSyncError("down")):
            names, _debug, ok = pbs.fetch_pbs_datastores(CONN)
        self.assertEqual(names, [])
        self.assertFalse(ok)

    def test_empty_pbs_without_errors_is_complete(self) -> None:
        with mock.patch.object(pbs, "_pbs_get_json", return_value=[]):
            events, _logs, complete = pbs.fetch_all_pbs_backups(CONN, {100})
        self.assertEqual(events, [])
        self.assertTrue(complete)

    def test_events_carry_pbs_and_datastore_as_storage(self) -> None:
        snapshots = [
            {"backup-type": "vm", "backup-id": "121", "backup-time": 1_760_000_000, "size": 10, "comment": "mgmfw"}
        ]
        with mock.patch.object(pbs, "_pbs_get_json", return_value=snapshots):
            events = pbs.fetch_pbs_backups({**CONN, "name": "pbs-hamburg"}, {121}, datastore="nas-b1")
        self.assertEqual([e["storage"] for e in events], ["pbs-hamburg/nas-b1"])
        self.assertEqual([e["guest_name"] for e in events], ["mgmfw"])
        self.assertEqual([e["location"] for e in events], ["pbs:pbs-hamburg/nas-b1"])

    def test_snapshot_still_being_synced_is_no_copy(self) -> None:
        # Seen live: a pull sync of vm/142 had created the snapshot, but its
        # manifest — and with it the size — comes last. Until then it is no copy.
        snapshots = [
            {"backup-type": "vm", "backup-id": "142", "backup-time": 1_763_245_137, "size": None},
            {"backup-type": "vm", "backup-id": "142", "backup-time": 1_763_100_000, "size": 10},
        ]
        with mock.patch.object(pbs, "_pbs_get_json", return_value=snapshots):
            events = pbs.fetch_pbs_backups({**CONN, "name": "pbs-berlin"}, {142}, datastore="nas-off")
        self.assertEqual([e["size_bytes"] for e in events], [10])

    def test_without_namespace_only_root_is_read(self) -> None:
        snap = {"backup-type": "vm", "backup-id": "121", "backup-time": 1_760_000_000, "size": 10}
        calls = []

        def fake_get(base_url, path, token_id, token_secret, **kwargs):
            calls.append((path, kwargs.get("query")))
            return [snap]

        with mock.patch.object(pbs, "_pbs_get_json", side_effect=fake_get):
            events = pbs.fetch_pbs_backups(CONN, {121}, datastore="nas-b1")
        self.assertEqual(len(events), 1)
        self.assertEqual(calls, [("/api2/json/admin/datastore/nas-b1/snapshots", None)])

    def test_namespace_subtree_is_read(self) -> None:
        snap = {"backup-type": "vm", "backup-id": "121", "backup-time": 1_760_000_000, "size": 10}
        calls = []

        def fake_get(base_url, path, token_id, token_secret, **kwargs):
            calls.append((path, kwargs.get("query")))
            if path.endswith("/namespace"):
                return [{"ns": ""}, {"ns": "kiel"}, {"ns": "kiel/north"}, {"ns": "bremen"}, {"ns": "other"}]
            ns = (kwargs.get("query") or {}).get("ns", "")
            return [snap] if ns == "kiel/north" else []

        conn = {**CONN, "name": "pbs-hamburg", "namespace": "kiel"}
        with mock.patch.object(pbs, "_pbs_get_json", side_effect=fake_get):
            events = pbs.fetch_pbs_backups(conn, {121}, datastore="nas-b1")
        self.assertEqual([e["location"] for e in events], ["pbs:pbs-hamburg/nas-b1/kiel/north"])
        self.assertEqual([e["storage"] for e in events], ["pbs-hamburg/nas-b1/kiel/north"])
        snapshot_queries = [q for path, q in calls if path.endswith("/snapshots")]
        self.assertEqual(snapshot_queries, [{"ns": "kiel"}, {"ns": "kiel/north"}])

    def test_namespace_missing_on_datastore_is_skipped(self) -> None:
        def fake_get(base_url, path, token_id, token_secret, **kwargs):
            if path.endswith("/namespace"):
                return [{"ns": ""}, {"ns": "other"}]
            raise AssertionError("snapshots must not be read")

        with mock.patch.object(pbs, "_pbs_get_json", side_effect=fake_get):
            events = pbs.fetch_pbs_backups({**CONN, "namespace": "kiel"}, {121}, datastore="nas-b1")
        self.assertEqual(events, [])

    def test_namespace_listing_failure_raises(self) -> None:
        with mock.patch.object(pbs, "_pbs_get_json", side_effect=pbs.PBSSyncError("timeout")):
            with self.assertRaises(pbs.PBSSyncError):
                pbs.fetch_pbs_backups({**CONN, "namespace": "kiel"}, {121}, datastore="nas-b1")


class DatastoreUsageTests(unittest.TestCase):
    def test_parses_usage_and_full_estimate(self) -> None:
        rows = [
            {"store": "nas-b1", "total": 1000, "used": 620, "avail": 380, "estimated-full-date": 1801000000},
            {"store": "nas-off", "total": 500, "used": 10, "avail": 490, "estimated-full-date": 0},
            {"store": "broken", "error": "not mounted"},
        ]
        with mock.patch.object(pbs, "_pbs_get_json", return_value=rows):
            usage = pbs.fetch_datastore_usage(CONN)
        self.assertEqual([u["store"] for u in usage], ["nas-b1", "nas-off"])
        self.assertEqual(usage[0]["used_bytes"], 620)
        self.assertEqual(usage[0]["estimated_full_at"].year, 2027)
        self.assertIsNone(usage[1]["estimated_full_at"])

    def test_past_full_estimate_is_dropped(self) -> None:
        rows = [{"store": "nas-pve-hamburg", "total": 100, "used": 75, "avail": 25, "estimated-full-date": 1776297600}]
        with mock.patch.object(pbs, "_pbs_get_json", return_value=rows):
            usage = pbs.fetch_datastore_usage(CONN)
        self.assertIsNone(usage[0]["estimated_full_at"])


class DatastoreAssessmentTests(unittest.TestCase):
    NOW = datetime(2026, 10, 11, tzinfo=UTC)

    def assess(self, used, full_in_days=None):
        full = self.NOW + timedelta(days=full_in_days) if full_in_days is not None else None
        return pbs.assess_datastore_usage(used, 100, full, self.NOW)

    def test_levels(self) -> None:
        self.assertEqual(self.assess(50), "ok")
        self.assertEqual(self.assess(80), "warning")
        self.assertEqual(self.assess(90), "critical")
        self.assertEqual(self.assess(60, full_in_days=40), "warning")
        self.assertEqual(self.assess(60, full_in_days=10), "critical")
        self.assertEqual(self.assess(60, full_in_days=400), "ok")

    def test_estimate_does_not_count_below_half_full(self) -> None:
        self.assertEqual(self.assess(49, full_in_days=10), "ok")
        self.assertEqual(self.assess(50, full_in_days=10), "critical")

    def test_past_full_estimate_is_ignored(self) -> None:
        # PBS extrapolates shrinking usage backwards: a past date means "not filling up".
        self.assertEqual(self.assess(75, full_in_days=-180), "ok")

    def test_unknown_total_is_ok(self) -> None:
        self.assertEqual(pbs.assess_datastore_usage(0, 0, None, self.NOW), "ok")


REMOTES = [{"name": "kiel", "host": "pbs-kiel.int.example.de", "fingerprint": "AA:BB", "auth-id": "sync@pbs"}]


class SyncJobTests(unittest.TestCase):
    def fetch(self, jobs, remotes=None, direction_error=False):
        calls = []

        def fake_get(base_url, path, token_id, token_secret, **kwargs):
            calls.append((path, kwargs.get("query")))
            if path.endswith("/config/remote"):
                return REMOTES if remotes is None else remotes
            if direction_error and kwargs.get("query"):
                raise pbs.PBSSyncError("PBS API returned HTTP 400 for /admin/sync: schema does not allow")
            return jobs

        with mock.patch.object(pbs, "_pbs_get_json", side_effect=fake_get):
            return pbs.fetch_pbs_sync_jobs(CONN), calls

    def test_pull_job_with_remote(self) -> None:
        jobs = [
            {
                "id": "s-kiel",
                "store": "nas-pve-hamburg",
                "ns": "kiel",
                "remote": "kiel",
                "remote-store": "nas-pbs-kiel",
                "schedule": "daily",
                "last-run-state": "OK",
                "last-run-endtime": 1_760_000_000,
                "next-run": 1_760_086_400,
            }
        ]
        result, calls = self.fetch(jobs)
        self.assertEqual(calls[0], ("/api2/json/admin/sync", {"sync-direction": "all"}))
        job = result[0]
        self.assertEqual(job["direction"], "pull")
        self.assertEqual((job["store"], job["ns"]), ("nas-pve-hamburg", "kiel"))
        self.assertEqual(
            (job["remote_name"], job["remote_host"], job["remote_fingerprint"]),
            ("kiel", "pbs-kiel.int.example.de", "AA:BB"),
        )
        self.assertEqual((job["remote_store"], job["remote_ns"]), ("nas-pbs-kiel", ""))
        self.assertEqual(job["last_run_state"], "OK")
        self.assertEqual(job["last_run_at"], datetime.fromtimestamp(1_760_000_000, UTC))
        self.assertEqual(job["next_run_at"], datetime.fromtimestamp(1_760_086_400, UTC))

    def test_push_and_local_jobs(self) -> None:
        jobs = [
            {"id": "p", "store": "a", "remote": "kiel", "remote-store": "b", "sync-direction": "push"},
            {"id": "l", "store": "copy", "remote-store": "main"},
        ]
        result, _ = self.fetch(jobs)
        self.assertEqual([j["direction"] for j in result], ["push", "pull"])
        self.assertEqual((result[1]["remote_name"], result[1]["remote_host"]), ("", ""))
        self.assertIsNone(result[1]["last_run_at"])

    def test_old_pbs_without_direction_parameter(self) -> None:
        result, calls = self.fetch(
            [{"id": "x", "store": "a", "remote": "kiel", "remote-store": "b"}], direction_error=True
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(calls[1], ("/api2/json/admin/sync", None))

    def test_running_job_has_no_end_but_a_start_from_its_upid(self) -> None:
        # PBS reports only the UPID while a job runs; start time is hex field 5.
        upid = "UPID:pbs-hamburg:0000ABCD:0012F00D:00000002:68F15A40:syncjob:s-kiel:sync@pbs:"
        result, _ = self.fetch(
            [{"id": "s", "store": "a", "remote": "kiel", "remote-store": "b", "last-run-upid": upid}]
        )
        self.assertEqual(result[0]["running_since"], datetime.fromtimestamp(0x68F15A40, UTC))
        self.assertIsNone(result[0]["last_run_at"])

    def test_finished_job_is_not_running(self) -> None:
        upid = "UPID:pbs:0000ABCD:0012F00D:00000002:68F15A40:syncjob:s:sync@pbs:"
        job = {
            "id": "s",
            "store": "a",
            "remote-store": "b",
            "last-run-upid": upid,
            "last-run-endtime": 1_760_000_000,
            "last-run-state": "OK",
        }
        result, _ = self.fetch([job])
        self.assertIsNone(result[0]["running_since"])

    def test_unknown_remote_keeps_name(self) -> None:
        result, _ = self.fetch([{"id": "x", "store": "a", "remote": "gone", "remote-store": "b"}], remotes=[])
        self.assertEqual((result[0]["remote_name"], result[0]["remote_host"]), ("gone", ""))


class CertFingerprintTests(unittest.TestCase):
    def test_fingerprint_of_the_certificate_the_pbs_serves(self) -> None:
        # Read from the TLS handshake: the certificates API needs Sys.Modify.
        der = b"certificate"
        expected = ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
        with (
            mock.patch.object(pbs.ssl, "get_server_certificate", return_value="PEM") as get,
            mock.patch.object(pbs.ssl, "PEM_cert_to_DER_cert", return_value=der),
        ):
            self.assertEqual(pbs.fetch_pbs_cert_fingerprints(CONN), [expected])
        self.assertEqual(get.call_args.args[0], ("pbs", 8007))

    def test_port_from_the_api_url(self) -> None:
        with (
            mock.patch.object(pbs.ssl, "get_server_certificate", return_value="PEM") as get,
            mock.patch.object(pbs.ssl, "PEM_cert_to_DER_cert", return_value=b"x"),
        ):
            pbs.fetch_pbs_cert_fingerprints({**CONN, "api_url": "https://pbs.example:9443/"})
        self.assertEqual(get.call_args.args[0], ("pbs.example", 9443))


class SyncProgressTests(unittest.TestCase):
    UPID = "UPID:pbs-hamburg:0000ABCD:0012F00D:00000002:68F15A40:syncjob:s-kiel:sync@pbs:"

    def state(self, total, tail, active=None):
        calls = []

        def fake(conn, path, **kwargs):
            calls.append(kwargs.get("query"))
            if kwargs["query"]["limit"] == "1":
                head = {"data": [{"n": 1, "t": "Starting"}], "total": total}
                if active is not None:
                    head["active"] = active
                return head
            return {"data": tail}

        with mock.patch.object(pbs, "_pbs_get_payload", side_effect=fake):
            return pbs.sync_task_state(CONN, self.UPID), calls

    def test_reads_only_the_end_of_a_long_log(self) -> None:
        tail = [
            {"n": 4801, "t": "percentage done: 45.31% (9/20 groups, 3/10 snapshots in group #10)"},
            {"n": 4802, "t": "sync snapshot vm/121/2026-10-16T20:00:01Z"},
        ]
        (percent, finished), calls = self.state(5000, tail, active=True)
        self.assertEqual((percent, finished), (45.31, False))
        self.assertEqual(calls[0], {"start": "0", "limit": "1", "test-status": "1"})
        self.assertEqual(calls[1], {"start": "4800", "limit": "200"})

    def test_finished_task_from_test_status(self) -> None:
        (percent, finished), _ = self.state(
            10, [{"n": 9, "t": "percentage done: 100.00% (20/20 groups)"}], active=False
        )
        self.assertEqual((percent, finished), (100.0, True))

    def test_finished_task_from_end_marker_on_older_pbs(self) -> None:
        tail = [{"n": 9, "t": "percentage done: 99.00% (19/20 groups)"}, {"n": 10, "t": "TASK OK"}]
        (_, finished), _ = self.state(10, tail)
        self.assertTrue(finished)

    def test_no_percentage_yet(self) -> None:
        (percent, finished), _ = self.state(1, [{"n": 1, "t": "Starting"}], active=True)
        self.assertEqual((percent, finished), (None, False))

    def test_running_job_carries_its_upid(self) -> None:
        def fake_get(base_url, path, token_id, token_secret, **kwargs):
            if path.endswith("/config/remote"):
                return []
            return [{"id": "s", "store": "a", "remote-store": "b", "last-run-upid": self.UPID}]

        with mock.patch.object(pbs, "_pbs_get_json", side_effect=fake_get):
            job = pbs.fetch_pbs_sync_jobs(CONN)[0]
        self.assertEqual(job["running_upid"], self.UPID)
        self.assertNotIn("running_percent", job)


class SyncTargetNamespaceTests(unittest.TestCase):
    def test_root_plus_sync_target_namespaces(self) -> None:
        rows = [{"ns": ""}, {"ns": "dresden"}, {"ns": "dresden/old"}, {"ns": "other"}]
        with mock.patch.object(pbs, "_pbs_get_json", return_value=rows):
            self.assertEqual(pbs.fetch_pbs_namespaces(CONN, "nas-off", ["dresden"]), ["", "dresden", "dresden/old"])

    def test_configured_scope_plus_sync_target(self) -> None:
        rows = [{"ns": ""}, {"ns": "kiel"}, {"ns": "dresden"}]
        with mock.patch.object(pbs, "_pbs_get_json", return_value=rows):
            self.assertEqual(
                pbs.fetch_pbs_namespaces({**CONN, "namespace": "kiel"}, "nas", ["dresden"]), ["dresden", "kiel"]
            )

    def test_missing_sync_target_on_this_datastore(self) -> None:
        with mock.patch.object(pbs, "_pbs_get_json", return_value=[{"ns": ""}]):
            self.assertEqual(pbs.fetch_pbs_namespaces(CONN, "nas-b1", ["dresden"]), [""])


class IsEncryptedTests(unittest.TestCase):
    def test_running_backup_without_crypt_mode_is_unknown(self) -> None:
        # While a backup runs, PBS has no manifest yet and lists the files without crypt-mode.
        files = [{"filename": "drive-scsi0.img.fidx", "size": 8192}, {"filename": "qemu-server.conf.blob", "size": 400}]
        self.assertIsNone(pbs._is_encrypted(files))

    def test_encrypted_and_plain_snapshots(self) -> None:
        self.assertTrue(pbs._is_encrypted([{"filename": "drive-scsi0.img.fidx", "crypt-mode": "encrypt"}]))
        self.assertFalse(pbs._is_encrypted([{"filename": "drive-scsi0.img.fidx", "crypt-mode": "none"}]))
        self.assertFalse(pbs._is_encrypted([{"filename": "drive-scsi0.img.fidx", "crypt-mode": "sign-only"}]))


class MaintenanceTasksTests(unittest.TestCase):
    def test_lists_only_running_gc_and_verify_with_their_datastore(self) -> None:
        rows = [
            {"upid": "UPID:a", "worker_type": "garbage_collection", "worker_id": "store-a", "starttime": 1_760_000_000},
            {
                "upid": "UPID:b",
                "worker_type": "verificationjob",
                "worker_id": "store-a:v-daily",
                "starttime": 1_760_000_100,
            },
            {
                "upid": "UPID:c",
                "worker_type": "verify_group",
                "worker_id": "store-b:/vm/104",
                "starttime": 1_760_000_200,
            },
            {"upid": "UPID:d", "worker_type": "prune", "worker_id": "store-a", "starttime": 1_760_000_300},
            {"upid": "UPID:e", "worker_type": "verify", "worker_id": "store-a", "starttime": 1, "endtime": 2},
        ]
        with mock.patch.object(pbs, "_pbs_get_payload", return_value={"data": rows}) as get:
            tasks = pbs.fetch_running_maintenance(CONN)
        self.assertEqual(get.call_args.kwargs["query"], {"running": "1", "limit": "0"})
        self.assertEqual(get.call_args.kwargs["timeout"], pbs.MAINTENANCE_TIMEOUT)
        self.assertEqual(
            [(t["kind"], t["store"], t["target"]) for t in tasks],
            [("gc", "store-a", ""), ("verify", "store-a", "v-daily"), ("verify", "store-b", "vm/104")],
        )
        self.assertEqual(tasks[0]["started"], datetime.fromtimestamp(1_760_000_000, UTC))

    def progress(self, kind, lines):
        tail = [{"n": i + 1, "t": text} for i, text in enumerate(lines)]

        def fake(conn, path, **kwargs):
            if kwargs["query"]["limit"] == "1":
                return {"data": tail[:1], "total": len(tail), "active": True}
            return {"data": tail}

        with mock.patch.object(pbs, "_pbs_get_payload", side_effect=fake):
            return pbs.maintenance_progress(CONN, "UPID:x", kind)

    def test_verify_progress_counts_groups_and_names_the_current_one(self) -> None:
        state = self.progress(
            "verify",
            [
                "verify group store-a:vm/103 (2 snapshots)",
                "percentage done: 41.67% (5/12 groups)",
                "verify group store-a:vm/104 (3 snapshots)",
                "verify store-a:vm/104/2026-10-16T20:00:01Z",
            ],
        )
        self.assertEqual(
            state,
            {
                "finished": False,
                "percent": 41.67,
                "done": 5,
                "total": 12,
                "unit": "groups",
                "group": "vm/104",
                "snapshot": "vm/104/2026-10-16T20:00:01Z",  # the snapshot it is at; no volume checked yet
                "snapshot_time": 1792180801,
                "volumes": [],
            },
        )

    def test_verify_progress_within_a_group_and_of_a_single_group(self) -> None:
        state = self.progress("verify", ["percentage done: 45.31% (9/20 groups, 3/10 snapshots in group #10)"])
        self.assertEqual((state["percent"], state["done"], state["total"]), (45.31, 9, 20))
        state = self.progress("verify", ["percentage done: 50.00% (1/2 snapshots)"])
        self.assertEqual((state["done"], state["total"], state["unit"]), (1, 2, "snapshots"))

    def test_verify_without_a_percentage_yet(self) -> None:
        self.assertEqual(self.progress("verify", ["verify datastore store-a", "found 12 groups"]), {"finished": False})

    def test_gc_phases_count_on_their_own(self) -> None:
        marking = self.progress(
            "gc",
            [
                "Start GC phase1 (mark used chunks)",
                "marked 17% (2040 of 12000 index files)",
                "marked 18% (2160 of 12000 index files)",
            ],
        )
        self.assertEqual(marking, {"finished": False, "phase": 1, "percent": 18.0, "done": 2160, "total": 12000})
        sweeping = self.progress(
            "gc",
            [
                "marked 100% (12000 of 12000 index files)",
                "Start GC phase2 (sweep unused chunks)",
                "processed 39% (1170000 chunks)",
                "processed 40% (1200000 chunks)",
            ],
        )
        self.assertEqual(sweeping, {"finished": False, "percent": 40.0, "chunks": 1200000, "phase": 2})
        just_switched = self.progress(
            "gc", ["marked 100% (12000 of 12000 index files)", "Start GC phase2 (sweep unused chunks)"]
        )
        self.assertEqual(just_switched, {"finished": False, "phase": 2})
        markers = self.progress("gc", ["Start GC phase3 (sweep unused chunk markers)", "processed 5% (10 chunks)"])
        self.assertEqual(markers["phase"], 3)

    def test_gc_progress_carries_the_times_of_its_log_lines(self) -> None:
        # As the task log API hands the lines out: each with the time PBS wrote it.
        sweeping = self.progress(
            "gc",
            [
                "2026-12-05T15:51:17+01:00: marked 100% (1112 of 1112 index files)",
                "2026-12-05T15:51:17+01:00: Start GC phase2 (sweep unused chunks)",
                "2026-12-05T15:51:40+01:00: processed 1% (25514 chunks)",
                "2026-12-05T15:59:43+01:00: processed 23% (585534 chunks)",
            ],
        )
        self.assertEqual((sweeping["phase"], sweeping["percent"]), (2, 23.0))
        self.assertEqual(sweeping["phase_started"], datetime(2026, 12, 5, 14, 51, 17, tzinfo=UTC))
        self.assertEqual(sweeping["at"], datetime(2026, 12, 5, 14, 59, 43, tzinfo=UTC))
        marking = self.progress(
            "gc",
            [
                "2026-12-05T10:52:54+01:00: starting garbage collection on store store-a",
                "2026-12-05T10:52:55+01:00: Start GC phase1 (mark used chunks)",
                "2026-12-05T10:55:46+01:00: marked 1% (12 of 1112 index files)",
                "2026-12-05T10:57:46+01:00: marked 2% (23 of 1112 index files)",
            ],
        )
        self.assertEqual((marking["phase"], marking["percent"], marking["done"]), (1, 2.0, 23))
        self.assertEqual(marking["phase_started"], datetime(2026, 12, 5, 9, 52, 55, tzinfo=UTC))
        self.assertEqual(marking["at"], datetime(2026, 12, 5, 9, 57, 46, tzinfo=UTC))

    def test_what_a_gc_freed_is_read_from_its_log(self) -> None:
        self.assertEqual(
            pbs.gc_log_result(
                [
                    "2026-12-05T16:28:17+01:00: Pending removals: 3.5 GiB (in 2112 chunks)",
                    "2026-12-05T16:28:17+01:00: Removed garbage: 12.5 GiB",
                    "2026-12-05T16:28:17+01:00: Removed chunks: 6124",
                ]
            ),
            (int(12.5 * 1024**3), int(3.5 * 1024**3)),
        )
        # nothing pending: PBS writes no line for it
        self.assertEqual(pbs.gc_log_result(["x: Removed garbage: 0 B", "x: Removed chunks: 0"]), (0, 0))
        self.assertIsNone(pbs.gc_log_result(["x: Start GC phase2 (sweep unused chunks)"]))  # no summary: unknown

    def test_what_a_gc_freed_is_the_status_exact_count_while_it_is_still_that_runs(self) -> None:
        log = [{"n": 1, "t": "x: Removed garbage: 1 GiB"}]
        status = {"upid": "UPID:this", "removed-bytes": 1234567, "pending-bytes": 89, "disk-bytes": 5}

        def fake(conn, path, **kwargs):
            if path.endswith("/gc"):
                return {"data": status}
            return {"total": 1, "active": False, "data": log}

        with mock.patch.object(pbs, "_pbs_get_payload", side_effect=fake):
            self.assertEqual(pbs.fetch_gc_result(CONN, "store-a", "UPID:this"), (1234567, 89))
            # a later GC's status says nothing of this run: its own log does
            self.assertEqual(pbs.fetch_gc_result(CONN, "store-a", "UPID:older"), (1024**3, 0))

    def test_the_sweep_of_a_finished_gc_runs_from_phase_2_to_its_last_line(self) -> None:
        lines = [
            "2026-12-05T10:52:55+01:00: Start GC phase1 (mark used chunks)",
            "2026-12-05T15:51:17+01:00: Start GC phase2 (sweep unused chunks)",
            "2026-12-05T16:27:17+01:00: processed 100% (2545000 chunks)",
            "2026-12-05T16:28:17+01:00: Removed garbage: 12.5 GiB",
            "2026-12-05T16:28:17+01:00: TASK OK",
        ]
        tail = [{"n": i + 1, "t": text} for i, text in enumerate(lines)]

        def fake(conn, path, **kwargs):
            if kwargs["query"]["limit"] == "1":
                return {"total": len(tail), "active": False, "data": tail[:1]}
            return {"data": tail}

        with mock.patch.object(pbs, "_pbs_get_payload", side_effect=fake):
            self.assertEqual(pbs.gc_sweep_seconds(CONN, "UPID:old"), 37 * 60)
        with mock.patch.object(pbs, "_pbs_get_payload", return_value={"total": 1, "data": [{"n": 1, "t": "TASK OK"}]}):
            self.assertIsNone(pbs.gc_sweep_seconds(CONN, "UPID:old"))

    PULL = (
        "2026-12-05T11:00:01+01:00: Starting datastore sync job 'pbs-b:store-a:store-off:site-a:bs-pull-0123-0'",
        "2026-12-05T11:00:01+01:00: Found 1 groups to sync (out of 25 total)",
        "2026-12-05T11:00:01+01:00: [vm/109]: re-sync snapshot 2026-11-27T18:01:01Z",
        "2026-12-05T11:00:03+01:00: [vm/109]: 2026-11-27T18:01:01Z: no data changes",
        "2026-12-05T11:00:03+01:00: [vm/109]: percentage done: 50.00% (1/2 snapshots)",
        "2026-12-05T11:00:04+01:00: [vm/109]: 2026-12-04T18:05:00Z: start sync",
        "2026-12-05T11:00:04+01:00: [vm/109]: 2026-12-04T18:05:00Z/qemu-server.conf.blob: sync archive",
        "2026-12-05T11:00:04+01:00: [vm/109]: 2026-12-04T18:05:00Z/drive-tpmstate0-backup.img.fidx: sync archive",
        "2026-12-05T11:00:05+01:00: [vm/109]: 2026-12-04T18:05:00Z/drive-tpmstate0-backup.img.fidx: downloaded 8.265 KiB (11.751 KiB/s)",
        "2026-12-05T11:00:05+01:00: [vm/109]: 2026-12-04T18:05:00Z/drive-scsi0.img.fidx: sync archive",
        "2026-12-05T12:04:16+01:00: [vm/109]: 2026-12-04T18:05:00Z/drive-scsi0.img.fidx: downloaded 9.341 GiB (2.484 MiB/s)",
        "2026-12-05T12:04:16+01:00: [vm/109]: 2026-12-04T18:05:00Z/drive-efidisk0.img.fidx: sync archive",
    )  # fmt: skip

    def pull(self, lines):
        tail = [{"n": i + 1, "t": text} for i, text in enumerate(lines)]

        def fake(conn, path, **kwargs):
            if kwargs["query"]["limit"] == "1":
                return {"data": tail[:1], "total": len(tail), "active": True}
            return {"data": tail}

        with mock.patch.object(pbs, "_pbs_get_payload", side_effect=fake):
            return pbs.pull_state(CONN, "UPID:p")

    def test_a_running_pull_names_the_disk_it_is_on_and_the_ones_through(self) -> None:
        # PBS logs nothing while it pulls a disk: its start, and what it fetched once it is through.
        on_disk = self.pull(self.PULL[:10])
        self.assertEqual(on_disk["archive"], "drive-scsi0.img.fidx")
        self.assertEqual(on_disk["since"], datetime(2026, 12, 5, 10, 0, 5, tzinfo=UTC))
        self.assertEqual(
            on_disk["done"], [{"archive": "drive-tpmstate0-backup.img.fidx", "bytes": 8463, "rate": 12033}]
        )
        later = self.pull(self.PULL)
        self.assertEqual(later["archive"], "drive-efidisk0.img.fidx")
        self.assertEqual(later["done"][1], {"archive": "drive-scsi0.img.fidx", "bytes": 10029822377, "rate": 2604662})
        # Between two archives or snapshots nothing is being pulled.
        self.assertNotIn("archive", self.pull(self.PULL[:9]))
        self.assertNotIn("archive", self.pull(self.PULL[:6]))
        self.assertEqual(self.pull([]), {"finished": False, "done": []})

    def test_last_run_is_the_same_job_finished_well(self) -> None:
        rows = [
            {"worker_type": "verificationjob", "worker_id": "store-a:v-daily", "starttime": 500},  # running
            {
                "worker_type": "verificationjob",
                "worker_id": "store-a:other",
                "starttime": 1,
                "endtime": 9,
                "status": "OK",
            },
            {
                "worker_type": "verificationjob",
                "worker_id": "store-a:v-daily",
                "starttime": 1,
                "endtime": 5,
                "status": "boom",
            },
            {
                "worker_type": "verificationjob",
                "worker_id": "store-a:v-daily",
                "starttime": 100,
                "endtime": 7900,
                "status": "OK",
            },
        ]
        with mock.patch.object(pbs, "_pbs_get_payload", return_value={"data": rows}):
            self.assertEqual(pbs.last_run_seconds(CONN, "verificationjob", "store-a:v-daily"), 7800)
            self.assertIsNone(pbs.last_run_seconds(CONN, "garbage_collection", "store-a"))


class JobConfigTests(unittest.TestCase):
    def _fetch(self, answers: dict[str, object], failed: dict[str, str] | None = None) -> list[dict]:
        def fake(base_url, path, token_id, token_secret, **kwargs):
            answer = answers[path.removeprefix("/api2/json")]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(pbs, "_pbs_get_json", side_effect=fake):
            return pbs.fetch_pbs_job_configs(CONN, failed)

    def test_gc_schedule_becomes_job(self) -> None:
        jobs = self._fetch(
            {
                "/config/prune": [],
                "/config/verify": [],
                "/config/sync": [],
                "/config/datastore": [{"name": "store-a", "gc-schedule": "sat 02:00"}, {"name": "store-b"}],
            }
        )
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["kind"], "gc")
        self.assertEqual(jobs[0]["job_id"], "gc:store-a")
        self.assertEqual(jobs[0]["store"], "store-a")
        self.assertEqual(jobs[0]["schedule"], "sat 02:00")
        self.assertIs(jobs[0]["enabled"], True)

    def test_disabled_prune_job(self) -> None:
        jobs = self._fetch(
            {
                "/config/prune": [{"id": "p1", "store": "store-a", "ns": "ns1", "schedule": "daily", "disable": 1}],
                "/config/verify": [{"id": "v1", "store": "store-a", "schedule": "mon 03:00", "comment": "c"}],
                "/config/sync": [{"id": "s1", "store": "store-a", "schedule": "hourly"}],
                "/config/datastore": [],
            }
        )
        by_kind = {j["kind"]: j for j in jobs}
        self.assertIs(by_kind["prune"]["enabled"], False)
        self.assertEqual(by_kind["prune"]["ns"], "ns1")
        self.assertIs(by_kind["verify"]["enabled"], True)
        self.assertEqual(by_kind["verify"]["comment"], "c")
        self.assertEqual(by_kind["sync"]["job_id"], "s1")

    def test_failing_endpoint_does_not_stop_the_others(self) -> None:
        failed: dict[str, str] = {}
        jobs = self._fetch(
            {
                "/config/prune": pbs.PBSSyncError("HTTP 403"),
                "/config/verify": [{"id": "v1", "store": "store-a", "schedule": "daily"}],
                "/config/sync": [],
                "/config/datastore": [],
            },
            failed,
        )
        self.assertEqual([j["kind"] for j in jobs], ["verify"])
        self.assertEqual(list(failed), ["prune"])


class TaskHistoryTests(unittest.TestCase):
    def test_task_history_parses_worker_ids(self) -> None:
        def row(upid, worker_type, worker_id, **kw):
            return {
                "upid": upid,
                "worker_type": worker_type,
                "worker_id": worker_id,
                "starttime": 1_760_000_000,
                "user": "u@pbs",
                **kw,
            }

        rows = [
            row("u1", "backup", "store-a:vm/100", endtime=1_760_000_100, status="OK"),
            row("u2", "verify_group", "store-a:ns1/vm/100", endtime=1_760_000_100, status="WARNINGS: 1"),
            row("u3", "verify_group", "store-a:ns1/ns2/ct/7", endtime=1_760_000_100, status="verify failed"),
            row("u4", "garbage_collection", "store-a", endtime=1_760_000_100, status="OK"),
            row("u5", "sync", "store-a", endtime=1_760_000_100, status="OK"),
            row("u6", "syncjob", "remote-a:store-r:store-a:ns1:job1", endtime=1_760_000_100, status="OK"),
            row("u7", "backup", "store-a:host/box"),
            row("u8", "prunejob", "store-a:job1", endtime=1_760_000_100, status="OK"),
            row("u9", "logrotate", "", endtime=1_760_000_100, status="OK"),
        ]
        with mock.patch.object(pbs, "_pbs_get_payload", return_value={"data": rows}) as payload:
            tasks = {t["upid"]: t for t in pbs.fetch_pbs_task_history(CONN, datetime(2025, 10, 1, tzinfo=UTC))}
        self.assertEqual(
            payload.call_args.kwargs["query"]["since"], str(int(datetime(2025, 10, 1, tzinfo=UTC).timestamp()))
        )
        self.assertNotIn("u9", tasks)
        self.assertEqual(
            (tasks["u1"]["kind"], tasks["u1"]["store"], tasks["u1"]["ns"], tasks["u1"]["group"]),
            ("backup", "store-a", "", "vm/100"),
        )
        self.assertIs(tasks["u1"]["ok"], True)
        self.assertEqual(tasks["u1"]["user"], "u@pbs")
        self.assertEqual((tasks["u2"]["kind"], tasks["u2"]["ns"], tasks["u2"]["group"]), ("verify", "ns1", "vm/100"))
        self.assertIs(tasks["u2"]["ok"], True)
        self.assertEqual((tasks["u3"]["ns"], tasks["u3"]["group"]), ("ns1/ns2", "ct/7"))
        self.assertIs(tasks["u3"]["ok"], False)
        self.assertEqual((tasks["u4"]["kind"], tasks["u4"]["group"]), ("gc", ""))
        self.assertEqual(tasks["u5"]["kind"], "sync")
        self.assertEqual(tasks["u6"]["kind"], "sync")
        self.assertEqual((tasks["u5"]["store"], tasks["u5"]["ns"]), ("store-a", ""))
        self.assertEqual((tasks["u6"]["store"], tasks["u6"]["ns"]), ("store-a", "ns1"))
        self.assertEqual(tasks["u6"]["group"], "")
        self.assertEqual(tasks["u7"]["group"], "host/box")
        self.assertIsNone(tasks["u7"]["ended"])
        self.assertIsNone(tasks["u7"]["ok"])
        self.assertEqual(tasks["u8"]["kind"], "prune")

    def test_task_history_pages_until_a_short_page(self) -> None:
        full = [
            {"upid": f"u{i}", "worker_type": "backup", "worker_id": "store-a:vm/1", "starttime": 1_760_000_000}
            for i in range(500)
        ]
        with mock.patch.object(pbs, "_pbs_get_payload", side_effect=[{"data": full}, {"data": full[:3]}]) as payload:
            tasks = pbs.fetch_pbs_task_history(CONN, datetime(2025, 10, 1, tzinfo=UTC))
        self.assertEqual(len(tasks), 503)
        self.assertEqual([c.kwargs["query"]["start"] for c in payload.call_args_list], ["0", "500"])

    def test_syncjob_with_unknown_id_shape_has_no_store_and_bad_rows_are_skipped(self) -> None:
        rows = [
            "garbage",
            {"worker_type": "backup", "starttime": 1_760_000_000},
            {"upid": "u1", "worker_type": "syncjob", "worker_id": "store-a:job1", "starttime": 1_760_000_000},
            {"upid": "u2", "worker_type": "syncjob", "worker_id": "-:-:store-a::job1", "starttime": 1_760_000_000},
        ]
        with mock.patch.object(pbs, "_pbs_get_payload", return_value={"data": rows}):
            tasks = {t["upid"]: t for t in pbs.fetch_pbs_task_history(CONN, datetime(2025, 10, 1, tzinfo=UTC))}
        self.assertEqual(sorted(tasks), ["u1", "u2"])
        self.assertEqual(tasks["u1"]["store"], "")
        self.assertEqual(tasks["u2"]["store"], "store-a")
