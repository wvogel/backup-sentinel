import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from app.i18n import DEFAULT_LANGUAGE, set_language
from app.services import pbs, pbs_activity
from app.web import activity

NOW = datetime(2026, 11, 26, 3, 24, tzinfo=UTC)
CONN = {"id": 7, "name": "pbs-a", "cluster_id": 1}


def task(kind="verify", worker_type="verificationjob", worker_id="store-a:v-daily", **extra):
    store, _, target = worker_id.partition(":")
    return {
        "upid": f"UPID:{worker_id}",
        "kind": kind,
        "worker_type": worker_type,
        "worker_id": worker_id,
        "store": store,
        "target": target,
        "started": NOW - timedelta(minutes=84),
    } | extra


class RefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        pbs_activity.clear()
        self.addCleanup(pbs_activity.clear)
        # The cluster's diagram: one datastore on this PBS, one on another.
        topology = {
            "columns": [
                [
                    {"conn_id": 7, "stores": [{"store": "store-a"}]},
                    {"conn_id": 8, "stores": [{"store": "store-x"}]},
                    {"conn_id": None, "stores": [{"store": "store-y"}]},
                ]
            ]
        }
        patcher = mock.patch.object(pbs_activity.topology_store, "load", return_value=topology)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_datastore_without_backups_of_the_cluster_is_ignored(self) -> None:
        tasks = [
            task(),
            task(kind="gc", worker_type="garbage_collection", worker_id="store-other"),
            task(kind="gc", worker_type="garbage_collection", worker_id="store-x"),  # another PBS's store
        ]
        with (
            mock.patch.object(pbs_activity, "fetch_running_maintenance", return_value=tasks),
            mock.patch.object(pbs_activity, "maintenance_progress", return_value={}) as progress,
            mock.patch.object(pbs_activity, "last_run", return_value=None),
        ):
            pbs_activity.refresh([CONN])
        self.assertEqual([t["store"] for t in pbs_activity.tasks(7)], ["store-a"])
        self.assertEqual(progress.call_count, 1)  # the other logs are not even read

    def test_nothing_is_asked_without_a_poll_and_a_pbs_only_every_30_s(self) -> None:
        with (
            mock.patch.object(pbs_activity, "fetch_running_maintenance", return_value=[task()]) as fetch,
            mock.patch.object(pbs_activity, "maintenance_progress", return_value={"percent": 42.9, "finished": False}),
            mock.patch.object(pbs_activity, "last_run", return_value={"seconds": 7800, "upid": "UPID:old"}) as last,
        ):
            self.assertEqual(pbs_activity.tasks(7), [])  # rendering a page asks no PBS
            fetch.assert_not_called()
            pbs_activity.refresh([CONN])
            pbs_activity.refresh([CONN])  # a second open page right after
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(last.call_count, 1)
        found = pbs_activity.tasks(7)
        self.assertEqual(found[0]["progress"]["percent"], 42.9)
        self.assertEqual(found[0]["last_seconds"], 7800)

    def test_state_ages_out_when_no_page_polls_any_more(self) -> None:
        with (
            mock.patch.object(pbs_activity, "fetch_running_maintenance", return_value=[task()]),
            mock.patch.object(pbs_activity, "maintenance_progress", return_value={}),
            mock.patch.object(pbs_activity, "last_run", return_value=None),
        ):
            pbs_activity.refresh([CONN])
        self.assertTrue(pbs_activity.tasks(7))
        self.assertEqual(pbs_activity.tasks(7, max_age=0), [])

    def test_unreachable_pbs_is_left_alone_for_a_while(self) -> None:
        with mock.patch.object(pbs_activity, "fetch_running_maintenance", side_effect=OSError("down")) as fetch:
            pbs_activity.refresh([CONN])
            with mock.patch.object(pbs_activity.time, "monotonic", return_value=pbs_activity.time.monotonic() + 60):
                pbs_activity.refresh([CONN])
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(pbs_activity.tasks(7), [])

    def test_finished_task_and_failed_log_read(self) -> None:
        tasks = [task(), task(kind="gc", worker_type="garbage_collection", worker_id="store-a")]

        def progress(conn, upid, kind):
            if kind == "gc":
                raise OSError("log unreadable")
            return {"finished": True}

        with (
            mock.patch.object(pbs_activity, "fetch_running_maintenance", return_value=tasks),
            mock.patch.object(pbs_activity, "maintenance_progress", side_effect=progress),
            mock.patch.object(pbs_activity, "last_run", return_value=None),
        ):
            pbs_activity.refresh([CONN])
        self.assertEqual([t["kind"] for t in pbs_activity.tasks(7)], ["gc"])  # still shown, without figures


class ViewTests(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")
        self.addCleanup(set_language, DEFAULT_LANGUAGE)

    def view(self, tasks):
        with mock.patch.object(pbs_activity, "tasks", return_value=tasks):
            return activity.view(7, NOW)

    def test_nothing_running(self) -> None:
        self.assertIsNone(self.view([]))
        self.assertIsNone(activity.view(None))

    def test_the_ring_of_one_snapshots_verify_is_the_share_of_its_volumes(self) -> None:
        """Measured on a volume that is through; a share that rests only on the start estimate does not
        fill the ring."""
        mib = 1024 * 1024
        log = [
            "2026-10-20T09:41:48+00:00: verify store-b:vm/100/2026-10-16T20:00:01Z",
            "2026-10-20T09:41:48+00:00:   check drive-scsi1.img.fidx",
            "2026-10-20T09:43:28+00:00:   verified 1024.00/1024.00 MiB in 100.00 seconds, speed 10.24/10.24 MiB/s (0 errors)",
            "2026-10-20T09:43:28+00:00:   check drive-scsi0.img.fidx",
        ]
        sizes = {"drive-scsi1.img.fidx": 1024 * mib, "drive-scsi0.img.fidx": 3072 * mib}
        one = {"worker_type": "verify_snapshot", "worker_id": "store-b:vm/100/2026-10-16T20:00:01Z"}
        now = datetime(2026, 10, 20, 9, 45, 8, tzinfo=UTC)  # 100 s into scsi0: 1 of 4 GiB through, 1 read since
        measured = pbs.verify_volumes(log) | {"sizes": sizes}
        guessed = pbs.verify_volumes(log[:2]) | {"sizes": {"drive-scsi1.img.fidx": 1024 * mib}}
        for progress, end, share in ((measured, None, 50), (guessed, now + timedelta(hours=1), None)):
            with (
                mock.patch.object(pbs_activity, "tasks", return_value=[task(**one, progress=progress)]),
                mock.patch.object(activity, "_guesser", return_value=lambda task, end=end: end),
            ):
                self.assertEqual(activity.view(7, now)["stores"]["store-b"]["kinds"], {"verify": share})

    def test_gc_and_verify_at_once(self) -> None:
        view = self.view(
            [
                task(
                    progress={"percent": 42.9, "done": 5, "total": 12, "unit": "groups", "group": "vm/104"},
                    last_seconds=7800,
                ),
                task(
                    kind="gc",
                    worker_type="garbage_collection",
                    worker_id="store-a",
                    progress={"phase": 1, "percent": 18.0, "done": 2160, "total": 12000},
                    last_seconds=None,
                ),
                task(worker_type="verify_snapshot", worker_id="store-b:vm/100/2026-10-16T20:00:01Z", progress={}),
            ]
        )
        self.assertEqual(view["kinds"], ["gc", "verify"])
        # Cut off, not rounded.
        self.assertEqual(view["stores"]["store-a"]["kinds"], {"verify": 42, "gc": 18})
        self.assertEqual(view["stores"]["store-b"]["kinds"], {"verify": None})
        lines = view["stores"]["store-a"]["tooltip"].split("\n")
        # the task's headline: what, and at the right its counter and since when
        self.assertTrue(lines[0].startswith("§§ Verify job v-daily ‖ 5 of 12 groups · since "))
        self.assertTrue(lines[0].endswith(" · 1 h 24 min"))
        self.assertEqual(lines[1], "Total: ⟦42 run⟧ 42 %")  # pairs: keys and values in two columns
        self.assertEqual(lines[2], "Now: vm/104")
        self.assertTrue(lines[3].startswith("Done: ≈ "))
        self.assertEqual(lines[4], "Last run: 2 h 10 min")
        self.assertEqual(
            lines[6:8], ["Phase: 1 of 3 · mark used chunks", "State: ⟦18 run⟧ 18 % · 2,160 of 12,000 index files"]
        )
        self.assertIn("§§ Verify job v-daily · store-a ‖ ", view["tooltip"])
        self.assertNotIn("no progress", view["stores"]["store-b"]["tooltip"])  # nothing known: no line for it

    def gc(self, **progress):
        return task(
            kind="gc",
            worker_type="garbage_collection",
            worker_id="store-a",
            started=NOW - timedelta(hours=5),
            progress=progress,
            last_seconds=None,
        )

    def test_a_sweeping_gc_ends_by_the_pace_of_its_phase(self) -> None:
        # 23 % of the sweep in 8 min 26 s: 22 s a percent.
        began = NOW - timedelta(seconds=506)
        sweeping = self.gc(phase=2, percent=23.0, chunks=585534, phase_started=began, at=NOW)
        self.assertEqual(pbs_activity.gc_eta(sweeping), began + timedelta(seconds=506) * (100 / 23.0))
        lines = self.view([sweeping])["stores"]["store-a"]["tooltip"].split("\n")
        self.assertEqual(lines[1:3], ["Phase: 2 of 3 · remove unused chunks", "State: ⟦23 run⟧ 23 %"])  # no chunk count
        self.assertIn("≈ 04:52", lines[3])
        # Too little of the phase done, or a log without times: no estimate.
        self.assertIsNone(pbs_activity.gc_eta(self.gc(phase=2, percent=2.0, phase_started=began, at=NOW)))
        self.assertIsNone(pbs_activity.gc_eta(self.gc(phase=2, percent=23.0, chunks=1)))

    def test_a_marking_gc_adds_the_sweep_of_the_last_run(self) -> None:
        began = NOW - timedelta(hours=2)
        marking = self.gc(phase=1, percent=50.0, done=556, total=1112, phase_started=began, at=NOW)
        # no earlier run: the end of the marking, the earliest the GC can end (measured beats any old guess)
        self.assertEqual(pbs_activity.gc_eta(marking), NOW + timedelta(hours=2))
        marking["last_sweep_seconds"] = 2400
        self.assertEqual(pbs_activity.gc_eta(marking), NOW + timedelta(hours=2, minutes=40))

    def test_running_pulls_are_read_with_the_look_and_found_by_their_upid(self) -> None:
        state = {"finished": False, "archive": "drive-scsi0.img.fidx", "done": []}
        jobs = [{"upid": "UPID:p", "job_id": "bs-pull-0123-0"}, {"upid": "UPID:q", "job_id": "bs-pull-0123-1"}]
        with (
            mock.patch.object(pbs_activity, "fetch_running_maintenance", return_value=[]),
            mock.patch.object(pbs_activity, "fetch_running_sync_jobs", return_value=jobs),
            mock.patch.object(pbs_activity, "pull_state", side_effect=[state, {"finished": True, "done": []}]),
        ):
            self.assertIsNone(pbs_activity.pull("UPID:p"))  # rendering asks no PBS
            pbs_activity.refresh([CONN])
        self.assertEqual(pbs_activity.pull("UPID:p"), state)
        self.assertIsNone(pbs_activity.pull("UPID:q"))  # over
        self.assertIsNone(pbs_activity.pull("UPID:p", max_age=0))  # stale

    def test_the_sweep_of_the_last_gc_is_read_once(self) -> None:
        running = task(kind="gc", worker_type="garbage_collection", worker_id="store-a")
        pbs_activity.clear()
        self.addCleanup(pbs_activity.clear)
        topology = {"columns": [[{"conn_id": 7, "stores": [{"store": "store-a"}]}]]}
        with (
            mock.patch.object(pbs_activity.topology_store, "load", return_value=topology),
            mock.patch.object(pbs_activity, "fetch_running_maintenance", return_value=[running]),
            mock.patch.object(pbs_activity, "maintenance_progress", return_value={"finished": False}),
            mock.patch.object(pbs_activity, "last_run", return_value={"seconds": 20000, "upid": "UPID:old"}),
            mock.patch.object(pbs_activity, "gc_sweep_seconds", return_value=2200) as sweep,
        ):
            pbs_activity.refresh([CONN])
            pbs_activity._next_look.clear()
            pbs_activity.refresh([CONN])
        self.assertEqual(sweep.call_count, 1)
        self.assertEqual(sweep.call_args.args[1], "UPID:old")
        found = pbs_activity.tasks(7)[0]
        self.assertEqual((found["last_seconds"], found["last_sweep_seconds"]), (20000, 2200))

    def test_eta_only_with_enough_to_go_on(self) -> None:
        start = NOW - timedelta(minutes=60)
        self.assertEqual(activity.verify_eta(start, 50.0, NOW), NOW + timedelta(minutes=60))
        self.assertIsNone(activity.verify_eta(start, 1.0, NOW))
        self.assertIsNone(activity.verify_eta(start, 100.0, NOW))
        self.assertIsNone(activity.verify_eta(NOW - timedelta(seconds=30), 50.0, NOW))
        self.assertIsNone(activity.verify_eta(None, 50.0, NOW))
