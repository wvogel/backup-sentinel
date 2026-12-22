import unittest
from datetime import UTC, datetime
from unittest import mock
from urllib import parse
from zoneinfo import ZoneInfo

from app.services import proxmox, proxmox_progress
from app.services.proxmox import (
    classify_schedule,
    fetch_backup_details,
    infer_backup_kind_by_vmid,
)
from app.services.proxmox_progress import _current_vm_log, _extract_vmid_from_task, _parse_running_backup_progress


class ProxmoxHelpersTests(unittest.TestCase):
    def test_classify_schedule_detects_daily_and_weekly_patterns(self) -> None:
        self.assertEqual(classify_schedule("daily"), "daily")
        self.assertEqual(classify_schedule("mon,wed,fri 03:00"), "daily")
        self.assertEqual(classify_schedule("sun 03:00"), "weekly")
        self.assertEqual(classify_schedule("*-*-* 03:00:00"), "daily")

    def test_infer_backup_kind_prefers_specific_weekly_over_catch_all(self) -> None:
        vms = [{"vmid": 100}, {"vmid": 101}]
        jobs = [
            {"id": "all-daily", "enabled": 1, "schedule": "daily", "vmid": "all"},
            {"id": "special-weekly", "enabled": 1, "schedule": "sun 03:00", "vmid": "101"},
        ]

        result = infer_backup_kind_by_vmid(vms, jobs)

        self.assertEqual(result[100], "daily")
        self.assertEqual(result[101], "weekly")

    def test_infer_backup_kind_prefers_specific_daily_over_specific_weekly(self) -> None:
        vms = [{"vmid": 101}]
        jobs = [
            {"id": "weekly", "enabled": 1, "schedule": "sun 03:00", "vmid": "101"},
            {"id": "daily", "enabled": 1, "schedule": "daily", "vmid": "101"},
        ]

        result = infer_backup_kind_by_vmid(vms, jobs)

        self.assertEqual(result[101], "daily")

    def test_parse_running_backup_progress_extracts_percent_and_eta(self) -> None:
        task = {"starttime": int(datetime(2026, 3, 29, 10, 0, tzinfo=UTC).timestamp())}
        lines = ["INFO: 86% (12.3 GiB of 14.3 GiB) in 120s, read: 100.0 MiB/s, write: 100.0 MiB/s"]

        progress = _parse_running_backup_progress(task, lines)

        self.assertEqual(progress["label"], "Backup 86%")
        self.assertEqual(progress["written_label"], "12.3 GiB")
        self.assertEqual(progress["target_label"], "14.3 GiB")
        self.assertIn("ETA:", progress["title"])

    def test_parse_running_backup_progress_extracts_percent_with_hour_minute_elapsed(self) -> None:
        task = {"starttime": int(datetime(2026, 3, 29, 6, 45, 33, tzinfo=UTC).timestamp())}
        lines = ["INFO: 53% (867.1 GiB of 1.6 TiB) in 2h 20m 40s, read: 127.6 MiB/s, write: 127.6 MiB/s"]

        progress = _parse_running_backup_progress(task, lines)

        self.assertEqual(progress["label"], "Backup 53%")
        self.assertEqual(progress["written_label"], "867.1 GiB")
        self.assertEqual(progress["target_label"], "1.6 TiB")
        self.assertIn("ETA:", progress["title"])

    def test_parse_running_backup_progress_extracts_dirty_bitmap_delta(self) -> None:
        task = {"starttime": int(datetime(2026, 3, 29, 10, 0, tzinfo=UTC).timestamp())}
        lines = [
            "INFO: using fast incremental mode (dirty-bitmap), 26.0 GiB dirty of 4.5 TiB total",
            "INFO: 2% (604.0 MiB of 26.0 GiB) in 3s, read: 201.3 MiB/s, write: 197.3 MiB/s",
        ]

        progress = _parse_running_backup_progress(task, lines)

        self.assertEqual(progress["delta_label"], "26.0 GiB")
        self.assertEqual(progress["full_label"], "4.5 TiB")
        self.assertIn("Delta: 26.0 GiB", progress["title"])


# One scheduled vzdump task backs up several VMs one after another.
MULTI_VM_LOG = [
    "INFO: starting new backup job: vzdump 100 103 --storage pbs",
    "INFO: Starting Backup of VM 100 (qemu)",
    "INFO: using fast incremental mode (dirty-bitmap), 1.0 GiB dirty of 32.0 GiB total",
    "INFO: 100% (1.0 GiB of 1.0 GiB) in 10s, read: 100.0 MiB/s, write: 100.0 MiB/s",
    "INFO: Finished Backup of VM 100 (00:00:12)",
    "INFO: Starting Backup of VM 103 (qemu)",
    "INFO: using fast incremental mode (dirty-bitmap), 4.0 GiB dirty of 64.0 GiB total",
]
MULTI_VM_TASK = {"upid": "UPID:pve1:0001:0002:6700:vzdump::root@pam:", "id": ""}


class MultiVMBackupJobTests(unittest.TestCase):
    def test_vmid_is_the_vm_currently_being_backed_up(self) -> None:
        self.assertEqual(_extract_vmid_from_task(MULTI_VM_TASK, MULTI_VM_LOG), 103)

    def test_progress_ignores_previous_vms_in_the_job(self) -> None:
        progress = _parse_running_backup_progress(MULTI_VM_TASK, _current_vm_log(MULTI_VM_LOG))
        self.assertNotIn("percent", progress)
        self.assertEqual(progress["delta_label"], "4.0 GiB")

    def test_single_vm_log_is_used_as_is(self) -> None:
        lines = ["INFO: 42% (1.0 GiB of 2.4 GiB) in 5s, read: 1 MiB/s, write: 1 MiB/s"]
        self.assertEqual(_current_vm_log(lines), lines)


class ProgressTimesTests(unittest.TestCase):
    # Real excerpt: 37 TiB VM, second VM of the job; progress lines only every ~30 min.
    JOB_START = int(datetime(2026, 10, 9, 18, 0, 1, tzinfo=UTC).timestamp())
    LOG = (
        "INFO: Starting Backup of VM 103 (qemu)",
        "INFO: Backup started at 2026-10-09 20:05:06",
        "INFO: creating Proxmox Backup Server archive 'vm/103/2026-10-09T18:05:06Z'",
        "INFO:  46% (17.2 TiB of 37.3 TiB) in 23h 27m 42s, read: 184.2 MiB/s, write: 184.2 MiB/s",
        "INFO:  47% (17.6 TiB of 37.3 TiB) in 1d 9m 56s, read: 154.5 MiB/s, write: 154.5 MiB/s",
    )

    def _progress(self, lines) -> dict:
        with mock.patch.object(proxmox_progress, "APP_TIMEZONE", ZoneInfo("Europe/Berlin")):
            return _parse_running_backup_progress({"starttime": self.JOB_START}, list(lines))

    def test_start_is_the_vm_start_from_the_pbs_archive_name(self) -> None:
        progress = self._progress(self.LOG)
        self.assertEqual(progress["started_at"], datetime(2026, 10, 9, 18, 5, 6, tzinfo=UTC))
        self.assertEqual(progress["started_at_label"], "09.10.2026 20:05")

    def test_eta_extrapolates_from_vm_start_and_runtime(self) -> None:
        # Current rate: 0.4 TiB in the last 2534 s (165.5 MiB/s); 19.7 TiB left
        # → 124800 s after 1d 9m 56s (86996 s) since the VM start.
        progress = self._progress(self.LOG)
        self.assertEqual(progress["eta"], datetime(2026, 10, 12, 4, 55, 2, tzinfo=UTC))
        self.assertEqual(progress["eta_label"], "12.10.2026 06:55")

    def test_backup_started_line_is_read_in_local_time_without_pbs_archive(self) -> None:
        lines = [line for line in self.LOG if "archive" not in line]
        self.assertEqual(self._progress(lines)["started_at_label"], "09.10.2026 20:05")

    def test_job_start_is_used_until_the_vm_logs_its_start(self) -> None:
        progress = self._progress([])
        self.assertEqual(progress["started_at_label"], "09.10.2026 20:00")
        self.assertNotIn("eta", progress)


class RunningBackupsForClustersTests(unittest.TestCase):
    def setUp(self) -> None:
        proxmox_progress._cache.clear()

    def test_nothing_cached_fetches_live_before_answering(self) -> None:
        # A page opened after a quiet spell must show running backups at
        # once, not only after a reload.
        def fake_fetch(cluster, nodes, timeout=5.0):
            if cluster["id"] == 1:
                return {103: {"percent": 48}}, True
            if cluster["id"] == 2:
                return {}, False  # a node's task list failed
            raise RuntimeError("boom")

        clusters = [({"id": i}, ["n1"]) for i in (1, 2, 3)]
        with mock.patch.object(proxmox_progress, "_fetch_running_backup_progress", side_effect=fake_fetch):
            result = proxmox_progress.cached_running_backups(clusters)
        self.assertEqual(result, {1: {103: {"percent": 48, "label": "Backup 48%", "title": ""}}, 2: None, 3: None})

    def test_slow_clusters_are_waited_for_only_briefly(self) -> None:
        import threading

        release = threading.Event()

        def fake_fetch(cluster, nodes, timeout=5.0):
            release.wait(2)
            if cluster["id"] == 1:
                return {103: {"percent": 48}}, True
            if cluster["id"] == 2:
                return {}, False  # a node's task list failed
            raise RuntimeError("boom")

        clusters = [({"id": i}, ["n1"]) for i in (1, 2, 3)]
        with (
            mock.patch.object(proxmox_progress, "_fetch_running_backup_progress", side_effect=fake_fetch),
            mock.patch.object(proxmox_progress, "_PAGE_WAIT_SECONDS", 0.05),
        ):
            # Slower than the wait: answers without it, refreshes behind the scenes.
            self.assertEqual(proxmox_progress.cached_running_backups(clusters), {1: None, 2: None, 3: None})
            release.set()
            proxmox_progress._executor.submit(lambda: None).result()
            for _ in range(50):
                if not proxmox_progress._inflight:
                    break
                threading.Event().wait(0.02)
            result = proxmox_progress.cached_running_backups(clusters)
        self.assertEqual(result, {1: {103: {"percent": 48, "label": "Backup 48%", "title": ""}}, 2: None, 3: None})

    def test_cache_avoids_a_second_pve_call(self) -> None:
        fetch = mock.Mock(return_value=({101: {}}, True))
        with mock.patch.object(proxmox_progress, "_fetch_running_backup_progress", fetch):
            proxmox_progress.running_backup_progress_cached({"id": 7}, ["n1"])
            progress, complete = proxmox_progress.running_backup_progress_cached({"id": 7}, ["n1"])
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(complete, True)
        self.assertEqual(list(progress), [101])


class FakePve:
    """A PVE node with running vzdump tasks; log pages as the API returns them
    ("start" skips that many lines, "total" counts all of them)."""

    def __init__(self, logs: dict[str, list[str]]) -> None:
        self.logs = logs
        self.pages: list[tuple[str, int, int]] = []
        self.task_lists = 0

    def get_json(self, base_url, path, auth_header, **kwargs):
        self.task_lists += 1
        return [{"upid": upid, "starttime": 1760040000} for upid in self.logs]

    def get_dict(self, base_url, path, auth_header, **kwargs):
        return {"status": "running"}

    def get_payload(self, base_url, path, auth_header, **kwargs):
        upid = parse.unquote(path.split("/tasks/")[1].removesuffix("/log"))
        start, limit = int(kwargs["query"]["start"]), int(kwargs["query"]["limit"])
        self.pages.append((upid, start, limit))
        lines = self.logs[upid]
        rows = [{"n": n, "t": text} for n, text in enumerate(lines[start : start + limit], start + 1)]
        return {"data": rows, "total": len(lines)}

    def patches(self):
        return (
            mock.patch.object(proxmox_progress, "_pve_get_json", side_effect=self.get_json),
            mock.patch.object(proxmox_progress, "_pve_get_dict", side_effect=self.get_dict),
            mock.patch.object(proxmox_progress, "_pve_get_payload", side_effect=self.get_payload),
        )


def _multi_vm_log(finished_lines: int) -> list[str]:
    """A job log: VM 100 done after `finished_lines` lines, VM 101 running."""
    log = ["INFO: starting new backup job: vzdump 100 101", "INFO: Starting Backup of VM 100 (qemu)"]
    log += [f"INFO: {i % 100}% (1 GiB of 2 GiB) in 1m 0s, read: 1 MiB/s, write: 1 MiB/s" for i in range(finished_lines)]
    log += ["INFO: Finished Backup of VM 100 (00:10:00)", "INFO: Starting Backup of VM 101 (qemu)"]
    log += ["INFO: creating Proxmox Backup Server archive 'vm/101/2026-10-09T18:00:01Z'"]
    log += ["INFO:  12% (12 GiB of 100 GiB) in 10m 0s, read: 20 MiB/s, write: 20 MiB/s"]
    return log


_CLUSTER = {"id": 11, "api_url": "https://pve", "api_user": "u@pve", "token_id": "t", "token_secret": "s"}


class IncrementalTaskLogTests(unittest.TestCase):
    CLUSTER = _CLUSTER

    def setUp(self) -> None:
        # Drain any background fetch a prior test left in flight before this test
        # patches _fetch_running_backup_progress — otherwise a not-yet-started
        # lingering fetch (e.g. for another cluster id) would call THIS test's
        # patched fetch and pollute `calls`. A no-op patch during the drain keeps
        # such a late fetch off the network so it finishes and clears itself.
        import threading as _threading

        with mock.patch.object(proxmox_progress, "_fetch_running_backup_progress", return_value=({}, True)):
            for _ in range(250):
                if not proxmox_progress._inflight:
                    break
                _threading.Event().wait(0.02)
        proxmox_progress._inflight.clear()
        proxmox_progress._cache.clear()
        proxmox_progress._task_logs.clear()

    def fetch(self, fake: FakePve):
        p1, p2, p3 = fake.patches()
        with p1, p2, p3:
            return proxmox_progress._fetch_running_backup_progress(self.CLUSTER, ["pve1"])

    def test_log_longer_than_5000_lines_still_yields_the_current_vm(self) -> None:
        fake = FakePve({"UPID:pve1:job": _multi_vm_log(7000)})
        progress, complete = self.fetch(fake)
        self.assertTrue(complete)
        self.assertEqual(list(progress), [101])
        self.assertEqual(progress[101]["percent"], 12)
        self.assertEqual(progress[101]["started_at"], datetime(2026, 10, 9, 18, 0, 1, tzinfo=UTC))
        # The head page and the tail back to VM 101's start, not the 7000 lines in between.
        read = sum(min(limit, 7005 - start) for _upid, start, limit in fake.pages)
        self.assertLess(read, 2100)

    def test_second_refresh_requests_only_new_lines(self) -> None:
        log = _multi_vm_log(10)
        fake = FakePve({"UPID:pve1:job": log})
        self.fetch(fake)
        first_total = len(log)
        log.append("INFO:  13% (13 GiB of 100 GiB) in 11m 0s, read: 20 MiB/s, write: 20 MiB/s")
        fake.pages.clear()
        progress, _ = self.fetch(fake)
        self.assertEqual(fake.pages, [("UPID:pve1:job", first_total, proxmox_progress._LOG_PAGE)])
        self.assertEqual(progress[101]["percent"], 13)
        # The current VM's start, read in the first refresh, is still known.
        self.assertEqual(progress[101]["started_at"], datetime(2026, 10, 9, 18, 0, 1, tzinfo=UTC))

    def test_large_gap_between_refreshes_reads_from_the_tail(self) -> None:
        log = _multi_vm_log(0)[:2]  # VM 100 just started
        fake = FakePve({"UPID:pve1:job": log})
        self.fetch(fake)
        log += _multi_vm_log(6000)[2:]  # meanwhile VM 100 finished, VM 101 runs
        progress, _ = self.fetch(fake)
        self.assertEqual(list(progress), [101])
        self.assertEqual(progress[101]["percent"], 12)

    def test_ended_tasks_are_forgotten(self) -> None:
        fake = FakePve({"UPID:pve1:job": _multi_vm_log(3)})
        self.fetch(fake)
        self.assertEqual(len(proxmox_progress._task_logs), 1)
        fake.logs.clear()
        self.assertEqual(self.fetch(fake), ({}, True))
        self.assertEqual(proxmox_progress._task_logs, {})

    def test_log_without_total_is_read_page_by_page(self) -> None:
        log = _multi_vm_log(2500)

        def get_page(start, limit):
            return log[start : start + limit], None

        state = proxmox_progress._read_task_log(get_page, proxmox_progress._TaskLog())
        self.assertEqual(state.read, len(log))
        self.assertEqual(state.section[0], "INFO: Starting Backup of VM 101 (qemu)")

    def test_one_fetch_serves_both_languages(self) -> None:
        fake = FakePve({"UPID:pve1:job": _multi_vm_log(3)})
        p1, p2, p3 = fake.patches()
        with p1, p2, p3:
            with mock.patch.object(proxmox_progress, "t", side_effect=lambda key, **kw: f"de:{key}"):
                german, _ = proxmox_progress.running_backup_progress_cached(self.CLUSTER, ["pve1"])
            with mock.patch.object(proxmox_progress, "t", side_effect=lambda key, **kw: f"en:{key}"):
                english, _ = proxmox_progress.running_backup_progress_cached(self.CLUSTER, ["pve1"])
        self.assertEqual(fake.task_lists, 1)
        self.assertTrue(german[101]["title"].startswith("de:"))
        self.assertTrue(english[101]["title"].startswith("en:"))
        # Translating one language's copy leaves the cached data alone.
        self.assertNotIn("title", proxmox_progress._cache[11][1][101])

    def test_concurrent_misses_cause_one_fetch(self) -> None:
        import threading

        release = threading.Event()
        calls = []

        def slow_fetch(cluster, nodes, timeout=5.0):
            calls.append(cluster["id"])
            release.wait(2)
            return {101: {"percent": 5}}, True

        results = []
        with mock.patch.object(proxmox_progress, "_fetch_running_backup_progress", side_effect=slow_fetch):
            threads = [
                threading.Thread(
                    target=lambda: results.append(proxmox_progress.running_backup_progress_cached(self.CLUSTER, []))
                )
                for _ in range(5)
            ]
            for thread in threads:
                thread.start()
            proxmox_progress.running_backup_progress_peek(self.CLUSTER, [])
            release.set()
            for thread in threads:
                thread.join(3)
        self.assertEqual(calls, [11])
        self.assertEqual(len(results), 5)
        self.assertTrue(all(progress[101]["percent"] == 5 and complete for progress, complete in results))


class ProgressThroughputTests(unittest.TestCase):
    def test_read_and_write_rates_from_the_latest_progress_line(self) -> None:
        lines = [
            "INFO:  46% (17.2 TiB of 37.3 TiB) in 23h 27m 42s, read: 184.2 MiB/s, write: 184.2 MiB/s",
            "INFO:  47% (17.6 TiB of 37.3 TiB) in 1d 9m 56s, read: 1.6 GiB/s, write: 154.5 MiB/s",
        ]
        progress = _parse_running_backup_progress({}, lines)
        self.assertEqual(progress["read_label"], "1.6 GiB/s")
        self.assertEqual(progress["write_label"], "155 MiB/s")

    def test_missing_rates_are_left_out(self) -> None:
        progress = _parse_running_backup_progress({}, ["INFO: 47% (17.6 TiB of 37.3 TiB) in 1d 9m 56s, done"])
        self.assertEqual(progress["percent"], 47)
        self.assertNotIn("read_label", progress)


class FetchFinishedBackupTasksTests(unittest.TestCase):
    def test_reads_only_new_finished_tasks(self) -> None:
        tasks = [
            {"upid": "UPID:new", "endtime": 1760040000},
            {"upid": "UPID:seen", "endtime": 1760040000},
            {"upid": "UPID:running"},  # no endtime yet
        ]
        log = [
            {"n": 1, "t": "INFO: Starting Backup of VM 100 (qemu)"},
            {"n": 2, "t": "INFO: creating Proxmox Backup Server archive 'vm/100/2026-10-09T18:00:01Z'"},
            {"n": 3, "t": "INFO: Finished Backup of VM 100 (00:05:05)"},
        ]
        cluster = {"api_url": "https://pve", "api_user": "u@pve", "token_id": "t", "token_secret": "s"}
        with (
            mock.patch.object(proxmox, "_pve_get_json", return_value=tasks),
            mock.patch.object(proxmox, "_pve_get", return_value=log) as get_log,
        ):
            result = proxmox.fetch_finished_backup_tasks(cluster, ["pve1"], {"UPID:seen"}, ZoneInfo("Europe/Berlin"))
        self.assertEqual([task.upid for task in result], ["UPID:new"])
        self.assertEqual(get_log.call_count, 1)
        self.assertEqual(result[0].runs[0].vmid, 100)
        self.assertEqual(result[0].runs[0].duration_seconds, 305)


class BackupLocationTaggingTests(unittest.TestCase):
    def setUp(self):
        self.config = [
            {"storage": "pbs-main", "type": "pbs", "server": "10.0.0.5", "datastore": "nas-b1", "fingerprint": "AA:BB"},
            {"storage": "nfs", "type": "nfs"},
        ]

    def fake(self, base_url, path, auth_header, **kwargs):
        if path == "/api2/json/storage":
            return self.config
        if path.endswith("/storage"):
            return [
                {"storage": "pbs-main", "content": "backup", "type": "pbs"},
                {"storage": "nfs", "content": "backup", "type": "nfs"},
            ]
        storage = path.split("/storage/")[1].split("/")[0]
        return [{"volid": f"{storage}:backup/vm/100/x", "vmid": 100, "ctime": 1_700_000_000, "size": 10}]

    def test_events_carry_their_location(self):
        with mock.patch.object(proxmox, "_pve_get_json", side_effect=self.fake):
            _latest, events, _errors = fetch_backup_details("https://pve", "a", [{"name": "pve1"}], [{"vmid": 100}])
        self.assertEqual(sorted(e["location"] for e in events), ["pbs:10.0.0.5/nas-b1", "pve:nfs"])
        # PBS storages keep their raw target so the sync can match the registered PBS.
        targets = [e["pbs_target"] for e in events if "pbs_target" in e]
        self.assertEqual([t["fingerprint"] for t in targets], ["AA:BB"])

    def test_pbs_storage_without_config_gets_no_location(self):
        # Without the storage config a PBS can't be identified; better no location than a fake 2nd copy.
        self.config = []
        with mock.patch.object(proxmox, "_pve_get_json", side_effect=self.fake):
            _latest, events, _errors = fetch_backup_details("https://pve", "a", [{"name": "pve1"}], [{"vmid": 100}])
        self.assertEqual(sorted(str(e["location"]) for e in events), ["None", "pve:nfs"])

    def test_unfinished_pbs_snapshot_is_skipped(self):
        # PVE lists a PBS snapshot that is still being synced with size 1 (PBS has
        # no size before the manifest). It must not become a second copy.
        def fake(base_url, path, auth_header, **kwargs):
            if path.endswith("/content"):
                storage = path.split("/storage/")[1].split("/")[0]
                return [{"volid": f"{storage}:backup/vm/100/x", "vmid": 100, "ctime": 1_700_000_000, "size": 1}]
            return self.fake(base_url, path, auth_header, **kwargs)

        with mock.patch.object(proxmox, "_pve_get_json", side_effect=fake):
            _latest, events, _errors = fetch_backup_details("https://pve", "a", [{"name": "pve1"}], [{"vmid": 100}])
        self.assertEqual([e["location"] for e in events], ["pve:nfs"])  # the vzdump file stays


class FetchBackupDetailsTests(unittest.TestCase):
    def _fake_pve(self, base_url, path, auth_header, **kwargs):
        if path.endswith("/storage"):
            return [{"storage": "nfs", "content": "backup", "type": "nfs"}]
        return [
            {"volid": "nfs:backup/vzdump-qemu-100.vma", "vmid": 100, "ctime": 1_700_000_000, "size": 10},
            {"volid": "nfs:backup/vzdump-qemu-200.vma", "vmid": 200, "ctime": 1_700_000_000, "size": 10},
            {"volid": "nfs:backup/vzdump-qemu-300.vma", "vmid": 300, "ctime": 1_700_000_000, "size": 10},
        ]

    def test_includes_backups_of_known_but_deleted_vms(self) -> None:
        nodes = [{"name": "pve1", "status": "online"}]
        vms = [{"vmid": 100, "name": "alive"}]
        with mock.patch.object(proxmox, "_pve_get_json", side_effect=self._fake_pve):
            latest, events, errors = fetch_backup_details("https://pve", "auth", nodes, vms, extra_vmids={200})
        self.assertEqual({e["vmid"] for e in events}, {100, 200})
        self.assertEqual(set(latest), {100, 200})
        self.assertEqual(errors, [])
        self.assertEqual({e["storage"] for e in events}, {"nfs"})

    def test_reports_unreachable_storage_as_error(self) -> None:
        def fake(base_url, path, auth_header, **kwargs):
            if path.endswith("/storage"):
                return [{"storage": "nfs", "content": "backup", "type": "nfs"}]
            raise proxmox.ProxmoxSyncError("timeout")

        nodes = [{"name": "pve1", "status": "online"}]
        with mock.patch.object(proxmox, "_pve_get_json", side_effect=fake):
            _latest, events, errors = fetch_backup_details("https://pve", "auth", nodes, [{"vmid": 100}])
        self.assertEqual(events, [])
        self.assertEqual(len(errors), 1)


class PbsStorageTargetTests(unittest.TestCase):
    def test_only_enabled_pbs_storages(self) -> None:
        config = [
            {
                "storage": "pbs-main",
                "type": "pbs",
                "server": "10.0.0.5",
                "datastore": "nas-b1",
                "fingerprint": "AA",
                "namespace": "x",
            },
            {"storage": "pbs-old", "type": "pbs", "server": "10.0.0.6", "datastore": "old", "disable": 1},
            {"storage": "nfs", "type": "nfs"},
        ]
        self.assertEqual(
            proxmox.pbs_storage_targets(config),
            [
                {
                    "storage_id": "pbs-main",
                    "server": "10.0.0.5",
                    "fingerprint": "AA",
                    "datastore": "nas-b1",
                    "namespace": "x",
                }
            ],
        )


class RateLabelTests(unittest.TestCase):
    def test_rates_are_rounded(self) -> None:
        self.assertEqual(proxmox_progress._round_rate("187.7 MiB/s"), "188 MiB/s")
        self.assertEqual(proxmox_progress._round_rate("1.6 GiB/s"), "1.6 GiB/s")
        self.assertEqual(proxmox_progress._round_rate("9.0 MiB/s"), "9 MiB/s")
        # Same rule as human_format, but no thousands separator: the label is
        # cached for every UI language.
        self.assertEqual(proxmox_progress._round_rate("1023.6 MiB/s"), "1024 MiB/s")
        self.assertEqual(proxmox_progress._round_rate("9.96 MiB/s"), "10 MiB/s")
        self.assertEqual(proxmox_progress._round_rate("n/a"), "n/a")


class QDeviceTests(unittest.TestCase):
    def test_qdevice_status(self) -> None:
        status = {"State": "Connected", "QNetd host": "10.0.0.9:5403", "Model": "Net", "Algorithm": "Fifty-Fifty split"}
        with mock.patch.object(proxmox, "_pve_get_dict", return_value=status) as get:
            self.assertEqual(
                proxmox.fetch_qdevice("https://pve", "a"),
                {"state": "Connected", "host": "10.0.0.9:5403", "model": "Net", "algorithm": "Fifty-Fifty split"},
            )
        self.assertEqual(get.call_args.args[1], "/api2/json/cluster/config/qdevice")

    def test_no_qdevice_is_an_empty_answer(self) -> None:
        with mock.patch.object(proxmox, "_pve_get_dict", return_value={}):
            self.assertEqual(proxmox.fetch_qdevice("https://pve", "a"), {})

    def test_unreadable_is_unknown(self) -> None:
        with mock.patch.object(proxmox, "_pve_get_dict", side_effect=proxmox.ProxmoxSyncError("403")):
            self.assertIsNone(proxmox.fetch_qdevice("https://pve", "a"))


class HaTests(unittest.TestCase):
    def fetch(self, resources, groups=None, rules=None):
        def fake(base_url, path, auth_header, **kwargs):
            if path.endswith("/ha/resources"):
                return resources
            if path.endswith("/ha/groups"):
                if groups is None:
                    raise proxmox.ProxmoxSyncError("501 not implemented")
                return groups
            if path.endswith("/ha/rules"):
                if rules is None:
                    raise proxmox.ProxmoxSyncError("501 not implemented")
                return rules
            raise AssertionError(path)

        with mock.patch.object(proxmox, "_pve_get_json", side_effect=fake):
            return proxmox.fetch_ha("https://pve", "a")

    def test_strict_node_affinity_rule(self) -> None:
        ha = self.fetch(
            [
                {"sid": "vm:100", "state": "started"},
                {"sid": "ct:101", "state": "started"},
                {"sid": "vm:102", "state": "stopped"},
            ],
            rules=[
                {
                    "rule": "db",
                    "type": "node-affinity",
                    "resources": "vm:100,ct:101",
                    "nodes": "pve1:2,pve2",
                    "strict": 1,
                },
                {"rule": "off", "type": "node-affinity", "resources": "vm:102", "nodes": "pve3", "disable": 1},
                {"rule": "sep", "type": "resource-affinity", "resources": "vm:100,vm:102", "affinity": "negative"},
            ],
        )
        self.assertEqual(ha[100], {"state": "started", "placement": "only", "nodes": ["pve1 (2)", "pve2"]})
        self.assertEqual(ha[101]["placement"], "only")
        self.assertEqual(ha[102], {"state": "stopped", "placement": None, "nodes": []})

    def test_preferred_and_avoided_nodes(self) -> None:
        ha = self.fetch(
            [{"sid": "vm:100", "state": "started"}, {"sid": "vm:101", "state": "started"}],
            rules=[
                {"rule": "a", "type": "node-affinity", "resources": "vm:100", "nodes": "pve1", "strict": 0},
                {
                    "rule": "b",
                    "type": "node-affinity",
                    "resources": "vm:101",
                    "nodes": "pve3",
                    "affinity": "negative",
                    "strict": 1,
                },
            ],
        )
        self.assertEqual((ha[100]["placement"], ha[100]["nodes"]), ("prefer", ["pve1"]))
        self.assertEqual((ha[101]["placement"], ha[101]["nodes"]), ("never", ["pve3"]))

    def test_groups_on_older_pve(self) -> None:
        ha = self.fetch(
            [
                {"sid": "vm:100", "state": "started", "group": "g1"},
                {"sid": "vm:101", "state": "started", "group": "g2"},
            ],
            groups=[{"group": "g1", "nodes": "pve1,pve2", "restricted": 1}, {"group": "g2", "nodes": "pve2:1"}],
        )
        self.assertEqual((ha[100]["placement"], ha[100]["nodes"]), ("only", ["pve1", "pve2"]))
        self.assertEqual((ha[101]["placement"], ha[101]["nodes"]), ("prefer", ["pve2 (1)"]))

    def test_unreadable_is_unknown(self) -> None:
        with mock.patch.object(proxmox, "_pve_get_json", side_effect=proxmox.ProxmoxSyncError("403")):
            self.assertIsNone(proxmox.fetch_ha("https://pve", "a"))


JOB_VMS = [
    {"vmid": 100, "node_name": "pve1", "pool": None},
    {"vmid": 101, "node_name": "pve2", "pool": "db"},
    {"vmid": 102, "node_name": "pve2", "pool": None},
    {"vmid": 103, "node_name": "pve1", "pool": None},
]


class JobStorageTests(unittest.TestCase):
    def test_direct_backup_targets_per_guest(self) -> None:
        jobs = [
            # Like `vzdump --all 1 --exclude 103 --storage pbs-main`.
            {"id": "main", "all": 1, "exclude": "103", "storage": "pbs-main", "schedule": "daily"},
            {"id": "side", "vmid": "103", "storage": "pbs-side", "schedule": "daily"},
            {"id": "pool", "pool": "db", "storage": "pbs-db", "schedule": "sun 03:00"},
            {"id": "node", "all": 1, "node": "pve2", "storage": "nfs-pve2", "schedule": "daily"},
            {"id": "off", "all": 1, "storage": "old", "enabled": 0},
        ]
        result = proxmox.job_storages_by_vmid(JOB_VMS, jobs)
        self.assertEqual(
            result,
            {
                100: ["pbs-main"],
                101: ["nfs-pve2", "pbs-db", "pbs-main"],
                102: ["nfs-pve2", "pbs-main"],
                103: ["pbs-side"],
            },
        )


class TemplateTests(unittest.TestCase):
    def test_templates_are_flagged(self) -> None:
        resources = [
            {"type": "node", "node": "pve1", "status": "online"},
            {"type": "qemu", "vmid": 9000, "node": "pve1", "name": "tpl", "template": 1},
            {"type": "lxc", "vmid": 101, "node": "pve1", "name": "ct"},
        ]

        def fake(base_url, path, auth_header, **kwargs):
            return resources if path.endswith("/cluster/resources") else []

        with (
            mock.patch.object(proxmox, "_pve_get_json", side_effect=fake),
            mock.patch.object(proxmox, "fetch_backup_details", return_value=({}, [], [])),
            mock.patch.object(proxmox, "fetch_qdevice", return_value={}),
            mock.patch.object(proxmox, "fetch_ha", return_value={}),
        ):
            inventory = proxmox.fetch_cluster_inventory(
                {"api_url": "https://pve", "api_user": "u", "token_id": "t", "token_secret": "s"}
            )
        self.assertEqual({vm["vmid"]: vm["is_template"] for vm in inventory.vms}, {9000: True, 101: False})


class HardwareTests(unittest.TestCase):
    def test_nodes_and_guests_carry_what_they_are_built_of_and_given(self) -> None:
        gib = 1024**3
        resources = [
            {"type": "node", "node": "pve1", "status": "online", "maxcpu": 64, "maxmem": 256 * gib},
            {"type": "node", "node": "pve2", "status": "offline"},
            {"type": "qemu", "vmid": 100, "node": "pve1", "name": "db", "status": "running", "maxcpu": 8},
            {"type": "lxc", "vmid": 101, "node": "pve1", "name": "ct", "status": "stopped", "maxcpu": 64},
            {"type": "qemu", "vmid": 102, "node": "pve1", "name": "x", "status": "running", "maxcpu": 2},
        ]
        asked = []

        def lists(base_url, path, auth_header, **kwargs):
            return resources if path.endswith("/cluster/resources") else []

        def dicts(base_url, path, auth_header, **kwargs):
            asked.append(path.removeprefix("/api2/json"))
            if path.endswith("/nodes/pve1/status"):
                return {"cpuinfo": {"model": "AMD EPYC 9354 32-Core Processor", "sockets": 1, "cores": 32, "cpus": 64}}
            if path.endswith("/qemu/100/config"):
                return {"sockets": 2, "cores": 4, "affinity": "0-7", "cpu": "host"}
            if path.endswith("/lxc/101/config"):
                return {"cores": 2}
            raise proxmox.ProxmoxSyncError("no")

        with (
            mock.patch.object(proxmox, "_pve_get_json", side_effect=lists),
            mock.patch.object(proxmox, "_pve_get_dict", side_effect=dicts),
            mock.patch.object(proxmox, "fetch_storage_config", return_value=[]),
            mock.patch.object(proxmox, "fetch_backup_details", return_value=({}, [], [])),
            mock.patch.object(proxmox, "fetch_qdevice", return_value={}),
            mock.patch.object(proxmox, "fetch_ha", return_value={}),
        ):
            inventory = proxmox.fetch_cluster_inventory(
                {"api_url": "https://pve", "api_user": "u", "token_id": "t", "token_secret": "s"}
            )
        # one status call per online node, none for the offline one
        self.assertEqual([path for path in asked if path.endswith("/status")], ["/nodes/pve1/status"])
        nodes = {node["name"]: node["hw"] for node in inventory.nodes}
        self.assertEqual(
            nodes["pve1"],
            {
                "model": "AMD EPYC 9354 32-Core Processor",
                "sockets": 1,
                "cores": 32,
                "threads": 64,
                "memory_bytes": 256 * gib,
            },
        )
        self.assertEqual(nodes["pve2"], {})
        vms = {vm["vmid"]: vm for vm in inventory.vms}
        self.assertEqual((vms[100]["running"], vms[100]["vcpus"]), (True, 8))
        self.assertEqual(vms[100]["hw"], {"sockets": 2, "cores": 4, "cpu": "host", "affinity": "0-7"})
        # a container's vCPUs are its config's cores, not the node's CPU count PVE lists
        self.assertEqual((vms[101]["running"], vms[101]["vcpus"], vms[101]["hw"]), (False, 2, {"cores": 2}))
        # the config not readable: PVE's figure, nothing known of the rest
        self.assertEqual((vms[102]["vcpus"], vms[102]["hw"]), (2, None))


class HaCallTests(unittest.TestCase):
    def test_pve9_rules_mean_no_groups_call_and_no_retries(self) -> None:
        calls = []

        def fake(base_url, path, auth_header, **kwargs):
            calls.append((path.rsplit("/", 1)[-1], kwargs.get("retries")))
            return []

        with mock.patch.object(proxmox, "_pve_get_json", side_effect=fake):
            proxmox.fetch_ha("https://pve", "a")
        self.assertEqual(calls, [("resources", None), ("rules", 0)])


class BulkFetchNodeTests(unittest.TestCase):
    def test_asks_a_node_where_the_storage_is_active_first(self) -> None:
        asked = []

        def fake(base_url, path, auth_header, **kwargs):
            if path.endswith("/storage"):
                active = 0 if "/pve1/" in path else 1
                return [{"storage": "pbs", "content": "backup", "type": "pbs", "active": active}]
            asked.append((path.split("/")[4], kwargs.get("retries")))
            return []

        nodes = [{"name": "pve1"}, {"name": "pve2"}]
        with mock.patch.object(proxmox, "_pve_get_json", side_effect=fake):
            _latest, _events, errors = fetch_backup_details(
                "https://pve", "a", nodes, [{"vmid": 100}], storage_config=[]
            )
        self.assertEqual(asked, [("pve2", 0)])
        self.assertEqual(errors, [])

    def test_failing_node_falls_through_without_waiting(self) -> None:
        asked = []

        def fake(base_url, path, auth_header, **kwargs):
            if path.endswith("/storage"):
                return [{"storage": "nfs", "content": "backup", "type": "nfs"}]
            asked.append((path.split("/")[4], kwargs.get("retries")))
            if "/pve1/" in path:
                raise proxmox.ProxmoxSyncError("storage 'nfs' is not available on node 'pve1'")
            return []

        nodes = [{"name": "pve1"}, {"name": "pve2"}]
        with mock.patch.object(proxmox, "_pve_get_json", side_effect=fake):
            fetch_backup_details("https://pve", "a", nodes, [{"vmid": 100}], storage_config=[])
        self.assertEqual(asked, [("pve1", 0), ("pve2", 2)])


class SkipStoragesTests(unittest.TestCase):
    def test_storages_read_directly_are_not_listed_through_pve(self) -> None:
        asked = []

        def fake(base_url, path, auth_header, **kwargs):
            if path.endswith("/storage"):
                return [
                    {"storage": "pbs-main", "content": "backup", "type": "pbs"},
                    {"storage": "nfs", "content": "backup", "type": "nfs"},
                ]
            asked.append(path.split("/storage/")[1].split("/")[0])
            return []

        with mock.patch.object(proxmox, "_pve_get_json", side_effect=fake):
            fetch_backup_details(
                "https://pve", "a", [{"name": "pve1"}], [{"vmid": 100}], storage_config=[], skip_storages={"pbs-main"}
            )
        self.assertEqual(asked, ["nfs"])


if __name__ == "__main__":
    unittest.main()


class PveStoragesTests(unittest.TestCase):
    def test_every_storage_with_its_content_nodes_and_flags(self) -> None:
        config = [
            {"storage": "local-zfs", "type": "zfspool", "content": "images,rootdir", "nodes": "n1,n2", "shared": 1},
            {"storage": "pbs-main", "type": "pbs", "content": "backup", "disable": 1},
        ]
        self.assertEqual(
            proxmox.pve_storages(config),
            [
                {
                    "storage_id": "local-zfs", "type": "zfspool", "content": ["images", "rootdir"],
                    "nodes": ["n1", "n2"], "shared": True, "disabled": False, "prune_backups": "", "preallocation": "", "backing": "",
                },
                {
                    "storage_id": "pbs-main", "type": "pbs", "content": ["backup"], "nodes": [],
                    "shared": False, "disabled": True, "prune_backups": "", "preallocation": "", "backing": "",
                },
            ],
        )  # fmt: skip


class RunningBackupsPerNodeTests(unittest.TestCase):
    """The conductor asks which nodes could not be read, and reads quietly."""

    def setUp(self) -> None:
        proxmox_progress._cache.clear()
        proxmox_progress._failed_nodes.clear()
        self.addCleanup(proxmox_progress._cache.clear)

    def fake_tasks(self, base_url, path, auth_header, **kwargs):
        if "/nodes/pve2/" in path:
            raise proxmox_progress.ProxmoxSyncError("no route to host")
        return []

    def test_only_the_failing_node_is_named(self) -> None:
        cluster = {**_CLUSTER, "id": 77}
        with mock.patch.object(proxmox_progress, "_pve_get_json", side_effect=self.fake_tasks):
            progress, failed = proxmox_progress.running_backups(cluster, ["pve1", "pve2", "pve3"])
        self.assertEqual((progress, failed), ({}, {"pve2"}))

    def test_quiet_reads_log_the_failure_at_debug(self) -> None:
        from app.services.api_client import quiet_reads

        cluster = {**_CLUSTER, "id": 78}
        with (
            mock.patch.object(proxmox_progress, "_pve_get_json", side_effect=self.fake_tasks),
            quiet_reads(),
            self.assertLogs(proxmox_progress.logger, "DEBUG") as logs,
        ):
            proxmox_progress.running_backups(cluster, ["pve2"])
        self.assertTrue(all(line.startswith("DEBUG") for line in logs.output), logs.output)
