"""The observer sees Backup Sentinel's own backups on PVE and the clusters' switches (stage 3; gated: TRUNCATEs tables,
every API fetcher is patched)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db
from app.services.conductor import emergency_backup, observer, planner
from app.services.conductor.planner import plan
from app.services.proxmox import PowerTasks

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)  # backup day began 28 Nov 17:30 UTC (18:30 Berlin)
DAY_START = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)
TARGET = ("pbs-a.example.de", "store-a", "", "vm/100")
OWN_UPID = "UPID:pve1:00004001:00008001:6929D000:vzdump:100:u@pve!t:"


def setUpModule() -> None:
    db.init_db()


class ObserverBackupCase(unittest.TestCase):
    def setUp(self) -> None:
        observer.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, scheduled_jobs, conductor_route, conductor_datastore, conductor_namespace,"
                " conductor_pbs, conductor_tasks, conductor_switches, conductor_takeover RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        db.finalize_cluster_registration(
            {"cluster_slug": "pve-berlin", "api_user": "u@pve", "token_id": "t", "token_secret": "s", "fingerprint": ""}
        )
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}, {"name": "pve2", "status": "online"}],
            [
                {"node_name": "pve1", "vmid": 100, "name": "web", "backup_kind": "daily", "last_backup_at": None},
                {"node_name": "pve1", "vmid": 102, "name": "db", "backup_kind": "daily", "last_backup_at": None},
                {"node_name": "pve2", "vmid": 101, "name": "mail", "backup_kind": "daily", "last_backup_at": None},
            ],
        )
        db.upsert_pbs_connection(self.cid, {"name": "pbs-a", "api_url": "https://pbs-a.example.de:8007",
                                            "api_token_id": "t", "api_token_secret": "s"})  # fmt: skip
        self.pbs = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": "pbs-a", "server": "pbs-a.example.de", "fingerprint": "",
                                               "datastore": "store-a", "namespace": "", "pbs_id": self.pbs}])  # fmt: skip
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a")
        self.vzdump: dict[int, dict] = {}
        self.failed_nodes: set[str] = set()
        self.writers: list[dict] = []
        self.recent: dict[str, list[dict]] = {}
        self.recent_asked: list[str] = []
        patches = [
            mock.patch.object(observer, "fetch_running_tasks", side_effect=lambda *_a, **_k: list(self.writers)),
            mock.patch.object(observer, "may_list_all_tasks", return_value=True),
            mock.patch.object(observer, "fetch_datastore_maintenance", return_value={}),
            mock.patch.object(observer, "fetch_gc_status", return_value=None),
            mock.patch.object(observer, "fetch_group_snapshots", return_value=[]),
            mock.patch.object(observer, "running_backups", side_effect=self.fake_vzdump),
            mock.patch.object(
                observer, "fetch_guest_power_tasks", return_value=PowerTasks({}, NOW - timedelta(days=30))
            ),
            mock.patch.object(observer.pve_tasks, "node_tasks", side_effect=self.fake_recent),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_vzdump(self, cluster: dict, nodes: list[str]):
        return {v: i for v, i in self.vzdump.items() if i["node"] in nodes}, set(self.failed_nodes) & set(nodes)

    def fake_recent(self, cluster: dict, node: str, *, running: bool, since=None, **_kw):
        assert running is False
        self.recent_asked.append(node)
        return [dict(r) for r in self.recent.get(node, [])]

    def own(self, vmid=100, *, started=NOW - timedelta(minutes=30), ended=NOW - timedelta(minutes=20), ok=True,
            detail="", upid=OWN_UPID, node="pve1") -> int:  # fmt: skip
        task_id = db.record_own_backup(cluster_id=self.cid, node=node, vmid=vmid, pbs_host=TARGET[0], store=TARGET[1],
                                       ns="", grp=f"vm/{vmid}", upid=upid, started_at=started, detail="starting")  # fmt: skip
        if ended is not None:
            db.finish_own_task(task_id, ended_at=ended, ok=ok, detail=detail)
        return task_id

    def snapshot(self, vmid: int, at: datetime) -> None:
        rows = [{"backup_type": "vm", "backup_id": str(vmid), "backup_time": int(at.timestamp()), "encrypted": True}]
        db.replace_pbs_snapshots(self.pbs, {("store-a", ""): rows})
        observer.invalidate()

    def guest(self, state, vmid: int):
        return next(g for g in state.guests if g.vmid == vmid)

    def event(self, vmid: int, at: datetime, status: str = "failed", upid: str | None = None) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_events (vm_id, started_at, status, upid, source)"
                " SELECT id, %s, %s, %s, 'pve' FROM vms WHERE cluster_id = %s AND vmid = %s",
                (at, status, upid, self.cid, vmid),
            )
            conn.commit()
        observer.invalidate()


class OwnBackupTests(ObserverBackupCase):
    def test_a_running_own_vzdump_is_ours(self) -> None:
        self.own(ended=None)
        self.vzdump = {100: {"node": "pve1", "upid": OWN_UPID, "started_at": NOW - timedelta(minutes=5)}}
        self.vzdump[101] = {"node": "pve2", "upid": "UPID:pve2:foreign", "started_at": NOW}
        state = observer.observe(NOW)
        ours = {t.group: t.ours for t in state.tasks if t.kind == "backup"}
        self.assertEqual(ours, {"vm/100": True, "vm/101": False})

    def test_an_own_backup_that_just_ended_counts_as_todays_backup(self) -> None:
        self.own()
        state = observer.observe(NOW)
        snaps = state.snaps[TARGET]
        self.assertEqual([(s.time, s.ended, s.verified, s.protected) for s in snaps],
                         [(NOW - timedelta(minutes=30), NOW - timedelta(minutes=20), None, None)])  # fmt: skip
        g = self.guest(state, 100)
        cluster = next(c for c in state.clusters if c.id == self.cid)
        self.assertFalse(planner.is_due(g, state.snaps.get(g.target), cluster))
        self.assertNotIn(("start_backup", "vm/100"), [(a.kind, a.group) for a in plan(state)])
        self.assertIn(("verify", TARGET), state.not_before)  # no verify of a snapshot the listing does not show

    def test_an_own_backup_that_ended_but_is_not_settled_yet_is_not_planned_again(self) -> None:
        # Seen live (v3.43.8): the tick after a backup's end planned the guest again (the executor settles only
        # after the plan) and the executor held it as own_open. Replay: running -> ended unsettled -> settled.
        db.set_conductor_cluster(self.cid, mode="active")
        task_id = self.own(ended=None, started=NOW - timedelta(minutes=5))
        self.vzdump = {100: {"node": "pve1", "upid": OWN_UPID, "started_at": NOW - timedelta(minutes=5)}}
        starts = lambda state: [a.group for a in plan(state) if a.kind == "start_backup"]  # noqa: E731
        self.assertNotIn("vm/100", starts(observer.observe(NOW)))  # running
        self.vzdump = {}  # PVE: ended; conductor_tasks: still open (settled after this tick's plan)
        state = observer.observe(NOW + timedelta(minutes=1))
        self.assertNotIn("vm/100", starts(state))
        db.finish_own_task(task_id, ended_at=NOW + timedelta(seconds=30), ok=True)
        state = observer.observe(NOW + timedelta(minutes=2))
        g = self.guest(state, 100)
        self.assertFalse(planner.is_due(g, state.snaps.get(g.target), state.clusters[0]))  # backed up tonight
        self.assertNotIn("vm/100", starts(state))
        self.assertNotIn("backup", {t.kind for t in state.tasks if t.group == "vm/100"})  # occupies no more

    def backups_on_target(self, state) -> list:
        return [t for t in state.tasks if t.kind == "backup" and t.ds == TARGET[:2]]

    def test_an_unsettled_backup_on_an_unread_node_frees_its_slots_and_is_never_counted_twice(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")
        self.own(ended=None, started=NOW - timedelta(minutes=20))
        self.failed_nodes = {"pve1"}  # the node's tasks cannot be read mid-backup
        self.writers = [{"kind": "backup", "store": TARGET[1], "ns": "", "group": "vm/100",
                         "started": NOW - timedelta(minutes=20), "upid": "UPID:pbs-a:writer"}]  # fmt: skip
        state = observer.observe(NOW)
        self.assertEqual(len(self.backups_on_target(state)), 1)  # PBS's writer only, not the row as well
        self.writers = []  # the writer is gone, the row stays open (its settle cannot read PVE)
        for minute in (1, 3, 5, 6, 30):
            state = observer.observe(NOW + timedelta(minutes=minute))
            self.assertEqual(self.backups_on_target(state), [], minute)  # its node was not read: no slot held
            self.assertIn(TARGET, state.open_backup_groups)
            self.assertNotIn("vm/100", [a.group for a in plan(state) if a.kind == "start_backup"], minute)

    def test_an_unsettled_backup_holds_node_and_slot_five_minutes_then_only_its_guest(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")
        self.own(ended=None, started=NOW - timedelta(minutes=20))  # ended on PVE, its status unreadable
        starts = lambda state: [a.group for a in plan(state) if a.kind == "start_backup"]  # noqa: E731
        for minute in (0, 5):
            state = observer.observe(NOW + timedelta(minutes=minute))
            self.assertEqual(len(self.backups_on_target(state)), 1, minute)
            self.assertNotIn("vm/102", starts(state), minute)  # the same node is held
        observer.reset()  # a restart starts the clock once more, at most five minutes
        for minute in (6, 11):
            state = observer.observe(NOW + timedelta(minutes=minute))
            self.assertEqual(len(self.backups_on_target(state)), 1, minute)
        for minute in (12, 60):
            state = observer.observe(NOW + timedelta(minutes=minute))
            self.assertEqual(self.backups_on_target(state), [], minute)
            self.assertNotIn("vm/100", starts(state), minute)  # the guest itself is never planned again
            self.assertIn("vm/102", starts(state), minute)  # its node is free

    def test_the_overlay_goes_once_the_listing_has_the_snapshot(self) -> None:
        self.own()
        self.snapshot(100, NOW - timedelta(minutes=29))
        snaps = observer.observe(NOW).snaps[TARGET]
        self.assertEqual([s.time for s in snaps], [NOW - timedelta(minutes=29)])

    def test_a_failed_or_old_own_backup_is_not_laid_over(self) -> None:
        self.own(ok=False, detail="job errors")
        self.own(vmid=102, started=DAY_START - timedelta(days=9), ended=DAY_START - timedelta(days=9), upid="")
        state = observer.observe(NOW)
        self.assertEqual(state.snaps.get(TARGET, ()), ())
        self.assertEqual(state.snaps.get(("pbs-a.example.de", "store-a", "", "vm/102"), ()), ())

    def test_a_foreign_single_guest_run_is_not_taken_for_a_backup_to_the_target(self) -> None:
        db.set_conductor_cluster(self.cid, mode="active")
        self.recent["pve1"] = [{"upid": "UPID:pve1:x:vzdump:100:root@pam:", "id": "100", "user": "root@pam",
                                "type": "vzdump", "starttime": int((NOW - timedelta(minutes=40)).timestamp()),
                                "endtime": int((NOW - timedelta(minutes=30)).timestamp()), "status": "OK"}]  # fmt: skip
        state = observer.observe(NOW)
        self.assertEqual(state.snaps.get(TARGET, ()), ())
        self.assertTrue(planner.is_due(self.guest(state, 100), (), state.clusters[0]))
        self.assertIsNone({n.name: n.settle_until for n in state.nodes}["pve1"])


class RecentRunTests(ObserverBackupCase):
    def setUp(self) -> None:
        super().setUp()
        db.set_conductor_cluster(self.cid, mode="active")
        started, ended = NOW - timedelta(minutes=50), NOW - timedelta(minutes=10)
        self.recent["pve1"] = [{"upid": "UPID:pve1:00000001:00000002:00000003:vzdump::root@pam:", "id": "",
                                "user": "root@pam", "type": "vzdump", "starttime": int(started.timestamp()),
                                "endtime": int(ended.timestamp()), "status": "OK"}]  # fmt: skip
        self.ended = ended

    def test_an_emergency_run_settles_its_node_for_70_minutes(self) -> None:
        with mock.patch.object(emergency_backup, "is_emergency_run", return_value=True):
            state = observer.observe(NOW)
        nodes = {n.name: n for n in state.nodes}
        self.assertEqual(nodes["pve1"].settle_until, self.ended + timedelta(minutes=70))
        self.assertIsNone(nodes["pve2"].settle_until)
        planned = {(a.node, a.group) for a in plan(state) if a.kind == "start_backup"}
        self.assertEqual(planned, {("pve2", "vm/101")})  # nothing on the settling node, the other node is free

    def test_a_scheduled_run_not_attributed_to_an_emergency_job_settles_nothing(self) -> None:
        state = observer.observe(NOW)
        self.assertIsNone({n.name: n.settle_until for n in state.nodes}["pve1"])
        self.assertIn(("pve1", "vm/100"), {(a.node, a.group) for a in plan(state) if a.kind == "start_backup"})

    def test_the_recent_runs_are_read_every_five_minutes(self) -> None:
        observer.observe(NOW)
        observer.observe(NOW + timedelta(minutes=1))
        self.assertEqual(sorted(self.recent_asked), ["pve1", "pve2"])
        with mock.patch.object(observer._time, "monotonic", return_value=observer._time.monotonic() + 301):
            observer.observe(NOW + timedelta(minutes=6))
        self.assertEqual(len(self.recent_asked), 4)

    def test_a_dry_run_cluster_reads_no_recent_runs(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        observer.observe(NOW)
        self.assertEqual(self.recent_asked, [])


class SwitchTests(ObserverBackupCase):
    def test_cluster_pause_stop_and_node_maintenance_reach_the_state(self) -> None:
        db.set_switch("cluster", str(self.cid), "pause", NOW + timedelta(hours=1), "alice@example.com")
        db.set_switch("node", f"{self.cid}/pve2", "maintenance", None, "alice@example.com")
        db.set_switch("node", f"{self.cid}/pve1", "maintenance", NOW - timedelta(minutes=1), "alice@example.com")
        state = observer.observe(NOW)
        (cluster,) = state.clusters
        self.assertEqual((cluster.pause_until, cluster.stopped), (NOW + timedelta(hours=1), False))
        nodes = {n.name: n.maintenance_until for n in state.nodes}
        self.assertIsNone(nodes["pve1"])  # expired
        self.assertEqual(nodes["pve2"], datetime.max.replace(tzinfo=UTC))
        self.assertEqual([a for a in plan(state) if a.kind == "start_backup"], [])  # paused
        db.set_switch("cluster", str(self.cid), "stop", None, "alice@example.com")
        self.assertTrue(observer.observe(NOW).clusters[0].stopped)
        db.clear_switch("cluster", str(self.cid))
        planned = {a.node for a in plan(observer.observe(NOW)) if a.kind == "start_backup"}
        self.assertEqual(planned, {"pve1"})  # pve2 in maintenance
        self.assertEqual(observer.cluster_switches(NOW)[1], {(self.cid, "pve2"): datetime.max.replace(tzinfo=UTC)})


class AttemptTests(ObserverBackupCase):
    def test_two_failed_own_backups_today_need_attention(self) -> None:
        self.own(ok=False, detail="job errors", started=NOW - timedelta(minutes=90), upid="UPID:a")
        self.assertEqual(self.guest(observer.observe(NOW), 100).attempts, 1)
        self.own(ok=False, detail="job errors", upid="UPID:b")
        state = observer.observe(NOW)
        g = self.guest(state, 100)
        self.assertEqual((g.attempts, g.needs_attention), (2, True))
        self.assertEqual(observer.attention(state), [(self.cid, 100)])
        self.own(vmid=102, ok=False, detail="job errors", started=DAY_START - timedelta(hours=1), upid="UPID:c")
        self.assertEqual(self.guest(observer.observe(NOW), 102).attempts, 0)  # yesterday's backup day

    def test_a_lock_timeout_is_not_an_attempt(self) -> None:
        for i, detail in enumerate(("node_busy: can't acquire lock", "not_started: OK", "manual", "")):
            self.own(ok=False if detail != "" else None, detail=detail, upid=f"UPID:{i}")
        g = self.guest(observer.observe(NOW), 100)
        self.assertEqual((g.attempts, g.needs_attention), (0, False))

    def test_an_own_failure_also_in_the_stored_history_counts_once(self) -> None:
        self.own(ok=False, detail="job errors", started=NOW - timedelta(minutes=30), upid="UPID:x")
        self.event(100, NOW - timedelta(minutes=29), upid="UPID:x")
        self.assertEqual(self.guest(observer.observe(NOW), 100).attempts, 1)
        self.event(100, NOW - timedelta(minutes=5), upid="UPID:other")  # a second, foreign failure
        self.assertEqual(self.guest(observer.observe(NOW), 100).attempts, 2)

    def test_a_failed_own_backup_sets_the_retry_gap(self) -> None:
        self.own(ok=False, detail="job errors", ended=NOW - timedelta(minutes=10), upid="UPID:g")
        state = observer.observe(NOW)
        self.assertEqual(state.not_before[("backup", TARGET)], NOW + timedelta(minutes=20))


class NamespaceTargetTests(ObserverBackupCase):
    """PBS names no namespace in a backup task's id: a backup into a namespace is listed as "store:vm/100"."""

    KEY = ("pbs-a.example.de", "store-a", "a", "vm/100")

    def setUp(self) -> None:
        super().setUp()
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": "pbs-a", "server": "pbs-a.example.de", "fingerprint": "",
                                               "datastore": "store-a", "namespace": "a", "pbs_id": self.pbs}])  # fmt: skip

    def listed(self, at: datetime, finished: bool, ns: str = "a") -> None:
        rows = [{"backup_type": "vm", "backup_id": "100", "backup_time": int(at.timestamp()), "encrypted": True,
                 "finished": finished}]  # fmt: skip
        db.replace_pbs_snapshots(self.pbs, {("store-a", ns): rows})
        observer.invalidate()

    def task(self, at: datetime, ok: bool) -> None:
        db.upsert_pbs_tasks(self.pbs, [{"upid": "UPID:pbs-a:w", "kind": "backup", "store": "store-a", "ns": "",
                                        "group": "vm/100", "started": at + timedelta(seconds=20),
                                        "ended": at + timedelta(minutes=10), "ok": ok}])  # fmt: skip
        observer.invalidate()

    def test_the_vzdump_takes_the_writer_without_a_namespace(self) -> None:
        start = NOW - timedelta(minutes=5)
        self.vzdump = {100: {"node": "pve1", "upid": "UPID:pve1:run", "started_at": start}}
        self.writers = [{"kind": "backup", "store": "store-a", "ns": "", "group": "vm/100",
                         "started": start + timedelta(seconds=20), "upid": "UPID:pbs-a:writer"}]  # fmt: skip
        state = observer.observe(NOW)
        backups = [(t.ds, t.ns, t.group, t.node) for t in state.tasks if t.kind == "backup"]
        self.assertEqual(backups, [(self.KEY[:2], "a", "vm/100", "pve1")])  # one task, in its namespace

    def test_of_two_writers_without_a_namespace_the_vzdump_takes_the_one_started_with_it(self) -> None:
        """Two namespaces of one datastore back up the same vmid: the other one's writer stays a task."""
        start = NOW - timedelta(minutes=50)
        self.vzdump = {100: {"node": "pve1", "upid": "UPID:pve1:run", "started_at": start}}
        self.writers = [
            {"kind": "backup", "store": "store-a", "ns": "", "group": "vm/100",
             "started": start + timedelta(minutes=40), "upid": "UPID:pbs-a:other"},
            {"kind": "backup", "store": "store-a", "ns": "", "group": "vm/100",
             "started": start + timedelta(seconds=20), "upid": "UPID:pbs-a:mine"},
        ]  # fmt: skip
        backups = sorted((t.ns, t.node, t.upid) for t in observer.observe(NOW).tasks if t.kind == "backup")
        self.assertEqual(backups, [("", "", "UPID:pbs-a:other"), ("a", "pve1", "UPID:pve1:run")])

    def test_an_own_backup_without_a_upid_is_the_row_nearest_in_time(self) -> None:
        at = NOW - timedelta(hours=1)
        row = {"host": "pbs-a.example.de", "store": "store-a", "group": "vm/100"}
        history = [
            {**row, "ns": "", "upid": "UPID:far", "started": at + timedelta(seconds=100)},
            {**row, "ns": "", "upid": "UPID:near", "started": at + timedelta(seconds=15)},
            {**row, "ns": "a", "upid": "UPID:named", "started": at + timedelta(seconds=110)},
        ]
        own = [{**row, "ns": "a", "upid": "", "started": at}]
        self.assertEqual(observer.match_own(history, own, ns_unnamed=True), [2])  # the one naming the namespace
        self.assertEqual(observer.match_own(history[:2], own, ns_unnamed=True), [1])  # else the nearest
        self.assertEqual(observer.match_own(history[:2], own), [None])

    def test_a_running_writer_without_a_namespace_keeps_its_snapshot_in_progress(self) -> None:
        start = NOW - timedelta(minutes=5)
        self.listed(start, finished=False)
        self.failed_nodes = {"pve1"}  # the vzdump is not seen: only PBS tells
        self.writers = [{"kind": "backup", "store": "store-a", "ns": "", "group": "vm/100",
                         "started": start + timedelta(seconds=20), "upid": "UPID:pbs-a:writer"}]  # fmt: skip
        state = observer.observe(NOW)
        self.assertEqual([(s.time, s.ended) for s in state.snaps[self.KEY]], [(start, None)])
        self.assertNotIn((*self.KEY[:2], "", "vm/100"), state.snaps)  # no group made up in the root namespace

    def test_what_a_failed_backup_left_behind_is_no_backup(self) -> None:
        start = NOW - timedelta(hours=1)
        self.listed(start, finished=False)
        self.task(start, ok=False)
        self.assertEqual(observer.observe(NOW).snaps.get(self.KEY, ()), ())

    def test_a_finished_backup_ends_with_its_task(self) -> None:
        start = NOW - timedelta(hours=1)
        self.listed(start, finished=True)
        self.task(start, ok=True)
        self.assertEqual([(s.time, s.ended) for s in observer.observe(NOW).snaps[self.KEY]],
                         [(start, start + timedelta(minutes=10))])  # fmt: skip

    def test_a_copy_in_a_namespace_a_pull_writes_into_names_nothing(self) -> None:
        """The source pruned the snapshot, its pulled copy (same time) is the only one left: not its place."""
        start = NOW - timedelta(hours=1)
        self.listed(start, finished=True, ns="b")
        self.task(start, ok=True)
        copy = ("pbs-a.example.de", "store-a", "b")
        with mock.patch.object(observer, "pull_namespaces", return_value={copy}):
            snaps = observer.observe(NOW).snaps
        self.assertEqual([(s.time, s.ended) for s in snaps[(*copy, "vm/100")]], [(start, start)])  # not the task's end

    def test_the_original_beside_its_pulled_copy_is_the_backups_place(self) -> None:
        start = NOW - timedelta(hours=1)
        db.replace_pbs_snapshots(self.pbs, {("store-a", ns): [
            {"backup_type": "vm", "backup_id": "100", "backup_time": int(start.timestamp()), "encrypted": True,
             "finished": True}] for ns in ("a", "b")})  # fmt: skip
        self.task(start, ok=True)
        copy = ("pbs-a.example.de", "store-a", "b")
        with mock.patch.object(observer, "pull_namespaces", return_value={copy}):
            snaps = observer.observe(NOW).snaps
        self.assertEqual([(s.time, s.ended) for s in snaps[self.KEY]], [(start, start + timedelta(minutes=10))])

    def test_the_same_time_in_two_namespaces_names_none(self) -> None:
        start = NOW - timedelta(hours=1)
        self.listed(start, finished=True)
        self.listed(start, finished=True, ns="b")
        self.task(start, ok=True)
        self.assertEqual([(s.time, s.ended) for s in observer.observe(NOW).snaps[self.KEY]], [(start, start)])
