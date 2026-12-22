"""The conductor's observer: the planner's State from the database and the
read-only API calls (gated: TRUNCATEs tables; every API fetcher is patched)."""

import os
import unittest
from datetime import UTC, datetime, time, timedelta
from typing import ClassVar
from unittest import mock
from zoneinfo import ZoneInfo

from app.i18n import t
from app.services.conductor import observer, pbs_release
from app.services.conductor import settings as chain
from app.services.conductor.planner import plan

BERLIN = ZoneInfo("Europe/Berlin")


class CalendarTests(unittest.TestCase):
    """Backup day, week and route cycle (pure)."""

    def test_day_start_is_the_last_start_time_at_or_before_now(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)  # 13:00 local
        self.assertEqual(observer.day_start(now, BERLIN, time(18, 30)), datetime(2026, 11, 27, 17, 30, tzinfo=UTC))
        evening = datetime(2026, 11, 28, 19, 0, tzinfo=UTC)  # 20:00 local
        self.assertEqual(observer.day_start(evening, BERLIN, time(18, 30)), datetime(2026, 11, 28, 17, 30, tzinfo=UTC))

    def test_day_start_exactly_at_start_time(self) -> None:
        now = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)  # 18:30 local
        self.assertEqual(observer.day_start(now, BERLIN, time(18, 30)), now)

    def test_day_start_across_a_dst_night(self) -> None:
        # The clocks go back on 25 Oct 2026 (03:00 CEST -> 02:00 CET).
        now = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
        start = observer.day_start(now, BERLIN, time(18, 30))
        self.assertEqual(start, datetime(2026, 10, 24, 16, 30, tzinfo=UTC))  # 18:30 CEST
        after = datetime(2026, 10, 25, 18, 0, tzinfo=UTC)  # 19:00 CET
        self.assertEqual(observer.day_start(after, BERLIN, time(18, 30)), datetime(2026, 10, 25, 17, 30, tzinfo=UTC))
        # Spring forward (29 Mar 2026): 18:30 is 16:30 UTC on that evening.
        spring = datetime(2026, 3, 29, 17, 0, tzinfo=UTC)
        self.assertEqual(observer.day_start(spring, BERLIN, time(18, 30)), datetime(2026, 3, 29, 16, 30, tzinfo=UTC))

    def test_week_start_on_the_weekly_day(self) -> None:
        now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)  # a Tuesday
        self.assertEqual(observer.week_start(now, BERLIN, time(18, 30), 4), datetime(2026, 11, 27, 17, 30, tzinfo=UTC))
        friday_evening = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)
        self.assertEqual(observer.week_start(friday_evening, BERLIN, time(18, 30), 4), friday_evening)
        friday_noon = datetime(2026, 11, 27, 11, 0, tzinfo=UTC)
        self.assertEqual(
            observer.week_start(friday_noon, BERLIN, time(18, 30), 4), datetime(2026, 11, 20, 17, 30, tzinfo=UTC)
        )

    def test_cycle_start_and_longest_window(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)  # Saturday
        self.assertEqual(observer.cycle_start(now, BERLIN, [4, "18:00"]), datetime(2026, 11, 27, 17, 0, tzinfo=UTC))
        windows = [{"from": [4, "18:00"], "to": [0, "07:00"]}, {"from": [0, "18:30"], "to": [1, "07:00"]}]
        self.assertEqual(observer.longest_window_s(windows), (61 * 60) * 60)
        self.assertIsNone(observer.longest_window_s([]))


class BackoffTests(unittest.TestCase):
    T0 = datetime(2026, 11, 28, 0, 0, tzinfo=UTC)

    def run_(self, minutes: int, ok: bool) -> tuple[datetime, datetime, bool]:
        start = self.T0 + timedelta(minutes=minutes)
        return (start, start + timedelta(minutes=5), ok)

    def test_one_failure_one_hour(self) -> None:
        until = observer.backoff_until([self.run_(0, True), self.run_(60, False)])
        self.assertEqual(until, self.T0 + timedelta(minutes=65) + timedelta(hours=1))

    def test_doubling_per_consecutive_failure(self) -> None:
        runs = [self.run_(0, False), self.run_(120, False), self.run_(400, False)]
        self.assertEqual(observer.backoff_until(runs), self.T0 + timedelta(minutes=405) + timedelta(hours=4))

    def test_capped_at_a_day(self) -> None:
        runs = [self.run_(i * 60, False) for i in range(10)]
        self.assertEqual(observer.backoff_until(runs), runs[-1][1] + timedelta(hours=24))

    def test_success_clears_it(self) -> None:
        self.assertIsNone(observer.backoff_until([self.run_(0, False), self.run_(60, True)]))
        self.assertIsNone(observer.backoff_until([]))


class PbsReaderTests(unittest.TestCase):
    """The PBS reads the observer adds in stage 2, against the fake PBS (docs/conductor-pbs-api.md)."""

    HOST = "pbs-frankfurt.example.com"
    CONN: ClassVar[dict[str, str]] = {
        "api_url": f"https://{HOST}:8007",
        "api_token_id": "sentinel@pbs!conductor",
        "api_token_secret": "x",
    }

    def setUp(self) -> None:
        import pytest
        from fake_pbs import FakePbs

        self.fake = FakePbs(self.HOST)
        self.fake.add_datastore("nas-a", **{"gc-schedule": "sat 03:00"})
        self.fake.add_datastore("nas-b")
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        self.fake.patch(patcher)

    def test_a_group_prune_task_names_its_group_and_a_prune_job_does_not(self) -> None:
        from app.services import pbs

        self.assertEqual(pbs._task_target("prune", "nas-a::vm/100"), ("nas-a", "", "vm/100"))
        self.assertEqual(pbs._task_target("prune", "nas-a:berlin/web:ct/7"), ("nas-a", "berlin/web", "ct/7"))
        self.assertEqual(pbs._task_target("prunejob", "nas-a:daily"), ("nas-a", "", ""))
        # Shapes seen live (PBS 4.2): a prune job run names the store only, a verify job run "store:job-id", a verify
        # of a group or snapshot in the root namespace has no empty ns part and an upper-case hex time.
        self.assertEqual(pbs._task_target("prunejob", "nas-a"), ("nas-a", "", ""))
        self.assertEqual(pbs._task_target("verificationjob", "nas-a:v-1234abcd-0001"), ("nas-a", "", ""))
        self.assertEqual(pbs._task_target("verify_group", "nas-a:vm/100"), ("nas-a", "", "vm/100"))
        self.assertEqual(pbs._task_target("verify_snapshot", "nas-a:vm/100/69F2C380"), ("nas-a", "", "vm/100"))
        # The synchronous prune of the fake (worker id as PBS writes it) reaches the history with its group.
        self.fake.add_snapshot("nas-a", "vm", "100", self.fake.now - timedelta(days=1), ns="berlin")
        self.fake.request(
            "POST",
            "/api2/json/admin/datastore/nas-a/prune",
            {"backup-type": "vm", "backup-id": "100", "ns": "berlin", "keep-last": "1"},
        )
        (row,) = pbs.fetch_pbs_task_history(self.CONN, self.fake.now - timedelta(days=1))
        self.assertEqual((row["kind"], row["store"], row["ns"], row["group"]), ("prune", "nas-a", "berlin", "vm/100"))

    def test_gc_status_gives_the_end_of_the_last_successful_run(self) -> None:
        from app.services import pbs

        self.assertIsNone(pbs.fetch_gc_status(self.CONN, "nas-a"))  # never ran
        upid = self.fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
        self.fake.advance(minutes=30)
        self.fake.finish(upid)
        self.assertEqual(pbs.fetch_gc_status(self.CONN, "nas-a"), self.fake.now)
        upid = self.fake.request("POST", "/api2/json/admin/datastore/nas-a/gc")
        self.fake.finish(upid, ok=False)
        self.assertIsNone(pbs.fetch_gc_status(self.CONN, "nas-a"))  # the last run failed

    def test_datastore_maintenance_mode(self) -> None:
        from app.services import pbs

        self.assertEqual(pbs.fetch_datastore_maintenance(self.CONN), {})
        self.fake.request("PUT", "/api2/json/config/datastore/nas-b", {"maintenance-mode": "offline,message=disk"})
        self.assertEqual(pbs.fetch_datastore_maintenance(self.CONN), {"nas-b": "offline,message=disk"})

    def test_a_schedule_less_sync_job_keeps_enabled_as_before(self) -> None:
        from app.services import pbs
        from app.services.conductor import prefill

        self.fake.add_job("verify", "v-none", store="nas-a")
        self.fake.add_job("sync", "s-none", store="nas-a", **{"remote-store": "x", "remote": "r"})
        jobs = {j["job_id"]: j for j in pbs.fetch_pbs_job_configs(self.CONN)}
        # `enabled` keeps its meaning (no `disable`); whether PBS starts it by itself is the job's `schedule`.
        self.assertEqual((jobs["v-none"]["enabled"], jobs["s-none"]["enabled"]), (True, True))
        self.assertEqual(jobs["s-none"]["schedule"], "")
        self.assertTrue(prefill._enabled(jobs["s-none"]))  # prefill still proposes its route

    def test_the_snapshots_of_one_group_with_their_verification(self) -> None:
        from app.services import pbs

        at = self.fake.add_snapshot("nas-a", "vm", "100", self.fake.now - timedelta(days=1), ns="berlin")
        self.fake.add_snapshot("nas-a", "vm", "101", self.fake.now - timedelta(days=1), ns="berlin")
        upid = self.fake.request(
            "POST", "/api2/json/admin/datastore/nas-a/verify",
            {"backup-type": "vm", "backup-id": "100", "ns": "berlin", "ignore-verified": "0"},
        )  # fmt: skip
        self.fake.finish(upid)
        rows = pbs.fetch_group_snapshots(self.CONN, "nas-a", "berlin", "vm/100")
        self.assertEqual(rows, [{"backup_time": at, "verify_state": "ok", "verify_upid": upid, "archive_sizes": {}}])


if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db
from app.services.conductor.model import Snap
from app.services.proxmox import PowerTasks

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)  # backup day began 27 Nov 17:30 UTC
DAY_START = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)


def setUpModule() -> None:
    db.init_db()


def _ts(value: datetime) -> int:
    return int(value.timestamp())


class ObserverTestCase(unittest.TestCase):
    def setUp(self) -> None:
        observer.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, scheduled_jobs, conductor_route, conductor_datastore, conductor_namespace,"
                " conductor_pbs, conductor_tasks, conductor_switches RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        db.finalize_cluster_registration(
            {"cluster_slug": "pve-berlin", "api_user": "u@pve", "token_id": "t", "token_secret": "s", "fingerprint": ""}
        )
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.create_cluster("pve-hamburg", "pve-hamburg", "https://pve-hamburg.example.de:8006", "secret")
        self.other = db.get_cluster_by_slug("pve-hamburg")["id"]
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}, {"name": "pve2", "status": "online"}],
            [
                {"node_name": "pve1", "vmid": 100, "name": "vm100", "backup_kind": "daily", "last_backup_at": None},
                {
                    "node_name": "pve2",
                    "vmid": 101,
                    "name": "ct101",
                    "guest_type": "lxc",
                    "backup_kind": "daily",
                    "last_backup_at": None,
                },
            ],
        )
        self.pbs_a = self.add_pbs(self.cid, "pbs-a")
        self.pbs_a_again = self.add_pbs(self.other, "pbs-a")  # one physical PBS, two registrations
        self.pbs_b = self.add_pbs(self.cid, "pbs-b")
        db.replace_pve_pbs_targets(
            self.cid,
            [
                {
                    "storage_id": "pbs-a",
                    "server": "pbs-a.example.de",
                    "fingerprint": "",
                    "datastore": "store-a",
                    "namespace": "",
                    "pbs_id": self.pbs_a,
                }
            ],
        )
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a")
        self.running: dict[str, list[dict]] = {}
        self.unreachable: set[str] = set()
        self.no_audit: set[str] = set()
        self.vzdump: dict[int, dict] = {}
        self.failed_nodes: set[str] = set()
        self.vzdump_of: dict[int, dict[int, dict]] = {}
        self.node_names: dict[int, str] = {}
        self.asked_nodes: list[list[str]] = []
        self.power: PowerTasks | Exception = PowerTasks({}, NOW - timedelta(days=30))
        self.calls: list[str] = []
        self.maintenance: dict[str, dict[str, str]] = {}  # host -> store -> maintenance-mode
        self.gc_status: dict[tuple[str, str], datetime] = {}  # (host, store) -> last successful GC end
        # (host, store, ns, group) -> the group's snapshots as PBS lists them now (or the error it raises)
        self.fresh: dict[tuple, list[dict] | Exception] = {}
        patches = [
            mock.patch.object(observer, "fetch_running_tasks", side_effect=self.fake_running),
            mock.patch.object(observer, "may_list_all_tasks", side_effect=self.fake_audit),
            mock.patch.object(observer, "fetch_datastore_maintenance", side_effect=self.fake_maintenance),
            mock.patch.object(observer, "fetch_gc_status", side_effect=self.fake_gc_status),
            mock.patch.object(observer, "fetch_group_snapshots", side_effect=self.fake_group_snapshots),
            mock.patch.object(observer, "running_backups", side_effect=self.fake_vzdump),
            mock.patch.object(observer, "fetch_guest_power_tasks", side_effect=self.fake_power),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    # --- fakes and helpers ---

    def add_pbs(self, cluster_id: int, name: str) -> int:
        db.upsert_pbs_connection(
            cluster_id,
            {
                "name": name,
                "api_url": f"https://{name}.example.de:8007",
                "api_token_id": "t",
                "api_token_secret": "s",
            },
        )
        return next(c["id"] for c in db.list_pbs_connections(cluster_id) if c["name"] == name)

    def host(self, conn: dict) -> str:
        return conn["api_url"].split("//")[1].split(":")[0]

    def fake_running(self, conn: dict, **_kw) -> list[dict]:
        host = self.host(conn)
        self.calls.append(f"tasks:{conn['id']}")
        if host in self.unreachable:
            raise observer.APIError("connection refused")
        return [dict(t) for t in self.running.get(host, [])]

    def fake_audit(self, conn: dict, **_kw) -> bool:
        self.calls.append(f"audit:{conn['id']}")
        if self.host(conn) in self.unreachable:
            raise observer.APIError("connection refused")
        return self.host(conn) not in self.no_audit

    def fake_maintenance(self, conn: dict, **_kw) -> dict[str, str]:
        self.calls.append(f"maintenance:{conn['id']}")
        if self.host(conn) in self.unreachable:
            raise observer.APIError("connection refused")
        answer = self.maintenance.get(self.host(conn), {})
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    def fake_group_snapshots(self, conn: dict, store: str, ns: str, group: str, **_kw) -> list[dict]:
        self.calls.append(f"snapshots:{store}:{ns}:{group}")
        answer = self.fresh[(self.host(conn), store, ns, group)]
        if isinstance(answer, Exception):
            raise answer
        return [dict(r) for r in answer]

    def fake_gc_status(self, conn: dict, store: str, **_kw) -> datetime | None:
        self.calls.append(f"gc_status:{conn['id']}:{store}")
        return self.gc_status.get((self.host(conn), store))

    def fake_vzdump(self, cluster: dict, nodes: list[str]) -> tuple[dict, set[str]]:
        self.calls.append(f"vzdump:{cluster['id']}")
        self.asked_nodes.append(sorted(nodes))
        source = self.vzdump_of.get(cluster["id"], self.vzdump)
        running = {vmid: item for vmid, item in source.items() if item["node"] in nodes}
        return running, self.failed_nodes & set(nodes)

    def fake_power(self, cluster: dict, **_kw) -> PowerTasks:
        self.calls.append(f"power:{cluster['id']}")
        if isinstance(self.power, Exception):
            raise self.power
        return self.power

    def task(self, kind: str, store: str, group: str = "", ns: str = "", started: datetime = NOW, **kw) -> dict:
        return {
            "upid": kw.get("upid", f"UPID:{kind}:{store}:{group}:{_ts(started)}"),
            "kind": kind,
            "store": store,
            "ns": ns,
            "group": group,
            "started": started,
            "remote": kw.get("remote", ""),
            "remote_store": kw.get("remote_store", ""),
        }

    def snapshot(self, pbs_id: int, store: str, group: str, at: datetime, ns: str = "", **kw) -> None:
        btype, bid = group.split("/")
        fields = ("backup_type", "backup_id", "backup_time", "finished", "verify_state", "verify_upid", "encrypted",
                  "size_bytes")  # fmt: skip
        existing = [r for r in db.list_pbs_snapshots([pbs_id]) if (r["store"], r["ns"]) == (store, ns)]
        rows = [{f: r[f] for f in fields} for r in existing]
        rows.append({"backup_type": btype, "backup_id": bid, "backup_time": _ts(at), **kw})
        db.replace_pbs_snapshots(pbs_id, {(store, ns): rows})

    def upid(self, node: str, kind: str, start: datetime, wid: str = "") -> str:
        return f"UPID:{node}:00000001:00000002:00000003:{_ts(start):08X}:{kind}:{wid}:root@pam:"

    def event(self, vmid: int, at: datetime, **kw) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO backup_events (vm_id, started_at, finished_at, duration_seconds, status, encrypted,
                                           verify_state, full_backup, locations, source)
                SELECT id, %s, %s, %s, %s, %s, %s, %s, %s, 'pbs' FROM vms WHERE cluster_id = %s AND vmid = %s
                """,
                (
                    at,
                    kw.get("finished"),
                    kw.get("duration"),
                    kw.get("status", "ok"),
                    kw.get("encrypted"),
                    kw.get("verify"),
                    kw.get("full"),
                    kw.get("locations"),
                    self.cid,
                    vmid,
                ),
            )
            conn.commit()

    def history(self, pbs_id: int, kind: str, store: str, group: str, start: datetime, minutes: int, ok, ns=""):
        db.upsert_pbs_tasks(
            pbs_id,
            [
                {
                    "upid": self.upid(self.node_of(pbs_id), kind, start, f"{store}:{ns}:{group}"),
                    "kind": kind,
                    "store": store,
                    "ns": ns,
                    "group": group,
                    "started": start,
                    "ended": start + timedelta(minutes=minutes) if ok is not None else None,
                    "ok": ok,
                }
            ],
        )

    def node_of(self, pbs_id: int) -> str:
        return self.node_names.get(pbs_id) or ("pbsb" if pbs_id == self.pbs_b else "pbsa")

    def guest(self, state, vmid: int):
        return next(g for g in state.guests if g.vmid == vmid)

    # --- tasks ---

    def test_a_datastore_carries_its_read_threads_and_whether_its_pbs_takes_them(self) -> None:
        key = ("pbs-a.example.de", "store-a")
        db.set_conductor_datastore(*key, mode="dry_run", verify_read_threads=6)
        d = next(d for d in observer.observe(NOW).datastores if d.key == key)
        self.assertEqual((d.verify_read_threads, d.read_threads_known), (6, True))
        pbs_release.clear()
        with mock.patch.object(pbs_release, "_get", return_value={"version": "4.0.18"}):
            d = next(d for d in observer.observe(NOW).datastores if d.key == key)
        self.assertEqual((d.verify_read_threads, d.read_threads_known), (6, False))

    def test_two_registrations_one_physical_pbs(self) -> None:
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        self.running["pbs-a.example.de"] = [self.task("gc", "store-a")]
        state = observer.observe(NOW)
        gcs = [t for t in state.tasks if t.kind == "gc"]
        self.assertEqual(len(gcs), 1)
        self.assertEqual(gcs[0].ds, ("pbs-a.example.de", "store-a"))
        self.assertFalse(gcs[0].ours)
        self.assertEqual([c for c in self.calls if c.startswith("tasks:")], [f"tasks:{self.pbs_a}"])
        self.assertEqual([d.known for d in state.datastores if d.key == ("pbs-a.example.de", "store-a")], [True])

    def test_pve_and_pbs_task_of_one_backup_appear_once(self) -> None:
        started = NOW - timedelta(minutes=10)
        self.vzdump = {100: {"node": "pve1", "upid": "UPID:pve1:vzdump", "started_at": started}}
        self.running["pbs-a.example.de"] = [self.task("backup", "store-a", "vm/100", started=started)]
        state = observer.observe(NOW)
        backups = [t for t in state.tasks if t.kind == "backup"]
        self.assertEqual(len(backups), 1)
        t = backups[0]
        self.assertEqual((t.node, t.cluster_id, t.upid), ("pve1", self.cid, "UPID:pve1:vzdump"))
        self.assertEqual((t.ds, t.ns, t.group), (("pbs-a.example.de", "store-a"), "", "vm/100"))

    def test_backup_seen_on_one_side_only(self) -> None:
        self.vzdump = {100: {"node": "pve1", "upid": "UPID:pve1:vzdump", "started_at": NOW}}
        self.running["pbs-a.example.de"] = [self.task("backup", "store-a", "vm/555")]
        state = observer.observe(NOW)
        backups = sorted((t.group, t.node, t.cluster_id, t.ds) for t in state.tasks if t.kind == "backup")
        target = ("pbs-a.example.de", "store-a")
        # The PVE-only vzdump writes to its guest's target: it holds a slot there.
        self.assertEqual(backups, [("vm/100", "pve1", self.cid, target), ("vm/555", "", None, target)])

    def test_unreachable_pbs_marks_unknown(self) -> None:
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        self.unreachable.add("pbs-a.example.de")
        with self.assertLogs(observer.logger, "WARNING") as logs:
            state = observer.observe(NOW)
        ds = {d.key: d for d in state.datastores}
        self.assertFalse(ds[("pbs-a.example.de", "store-a")].known)
        self.assertEqual(len(logs.output), 1)
        # Next minute: no new request (back-off) and no new log line.
        self.calls.clear()
        with self.assertNoLogs(observer.logger, "WARNING"):
            state = observer.observe(NOW + timedelta(minutes=1))
        self.assertNotIn(f"tasks:{self.pbs_a}", self.calls)
        self.assertFalse({d.key: d for d in state.datastores}[("pbs-a.example.de", "store-a")].known)

    def test_missing_task_rights_marks_unknown(self) -> None:
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        self.no_audit.add("pbs-a.example.de")
        state = observer.observe(NOW)
        self.assertFalse({d.key: d for d in state.datastores}[("pbs-a.example.de", "store-a")].known)

    def test_one_unreadable_node_goes_offline_alone(self) -> None:
        db.set_conductor_cluster(self.cid, night_end="13:30")  # stage 3: NOW (13:00 local) inside the night window
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO nodes (cluster_id, name, status) VALUES (%s, 'pve3', 'online'), (%s, 'pve4', 'offline')",
                (self.cid, self.cid),
            )
            conn.commit()
        self.failed_nodes = {"pve2"}
        with self.assertLogs(observer.logger, "WARNING") as logs:
            state = observer.observe(NOW)
        self.assertEqual(self.asked_nodes, [["pve1", "pve2", "pve3"]])  # a node stored offline is not asked
        self.assertEqual(
            {n.name: n.online for n in state.nodes}, {"pve1": True, "pve2": False, "pve3": True, "pve4": False}
        )
        self.assertEqual(len(logs.output), 1)
        self.assertIn("pve2", logs.output[0])
        planned = [(a.kind, a.node) for a in plan(state)]
        self.assertIn(("start_backup", "pve1"), planned)  # the others are still planned
        self.assertNotIn(("start_backup", "pve2"), planned)
        # Next minute the failing node is left alone (no new request, no new line).
        with self.assertNoLogs(observer.logger, "WARNING"):
            observer.observe(NOW + timedelta(minutes=1))
        self.assertEqual(self.asked_nodes[-1], ["pve1", "pve3"])

    def test_unregistered_cluster_has_no_readable_node(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE clusters SET token_secret = NULL WHERE id = %s", (self.cid,))
            conn.commit()
        state = observer.observe(NOW)
        self.assertEqual({n.online for n in state.nodes}, {False})
        self.assertNotIn(f"vzdump:{self.cid}", self.calls)

    # --- guests ---

    def test_guest_target_offsite_and_cluster_calendar(self) -> None:
        rid = db.upsert_conductor_route(
            src_host="pbs-a.example.de",
            src_store="store-a",
            src_ns="",
            dst_host="pbs-b.example.de",
            dst_store="store-b",
            dst_ns="berlin",
        )
        db.set_conductor_cluster(self.cid, default_offsite_route=rid)
        state = observer.observe(NOW)
        g100, g101 = self.guest(state, 100), self.guest(state, 101)
        self.assertEqual(g100.target, ("pbs-a.example.de", "store-a", "", "vm/100"))
        self.assertEqual(g101.target, ("pbs-a.example.de", "store-a", "", "ct/101"))
        self.assertEqual(g100.offsite, ("pbs-b.example.de", "store-b", "berlin", "vm/100"))
        self.assertEqual(g100.route_id, rid)
        (cluster,) = state.clusters
        self.assertEqual((cluster.mode, cluster.day_start), ("dry_run", DAY_START))
        route = next(r for r in state.routes if r.id == rid)
        self.assertTrue(route.window_open)  # Saturday noon: inside the weekend window
        self.assertEqual(route.window_end, datetime(2026, 11, 30, 6, 0, tzinfo=UTC))
        self.assertEqual(route.cycle_start, datetime(2026, 11, 27, 17, 0, tzinfo=UTC))
        self.assertEqual(route.longest_window_s, 61 * 3600)

    # --- the chain: the observer reads what the page shows -------------------------------------------

    def datastore_of(self, state, store: str = "store-a"):
        return next(d for d in state.datastores if d.key == ("pbs-a.example.de", store))

    def test_a_pbs_level_gc_interval_and_an_app_level_verify_age_reach_the_planner(self) -> None:
        from app.services import pbs_topology
        from app.services.conductor import app_defaults, page

        ds = self.datastore_of(observer.observe(NOW))
        self.assertEqual((ds.gc_interval_days, ds.verify_recheck_days), (7, 30))  # nothing set anywhere: built-in
        db.set_conductor_pbs("pbs-a.example.de", gc_interval_days=5)
        app_defaults.save("maintenance", {"verify_recheck_days": 11}, "tester")
        self.addCleanup(app_defaults.reset, "maintenance", "tester")
        ds = self.datastore_of(observer.observe(NOW))
        self.assertEqual((ds.gc_interval_days, ds.verify_recheck_days), (5, 11))
        # The datastore's own number wins; empty again, the PBS's applies.
        db.set_conductor_datastore("pbs-a.example.de", "store-a", gc_interval_days=3)
        self.assertEqual(self.datastore_of(observer.observe(NOW)).gc_interval_days, 3)
        db.set_conductor_datastore("pbs-a.example.de", "store-a", gc_interval_days=None)
        self.assertEqual(self.datastore_of(observer.observe(NOW)).gc_interval_days, 5)
        # The page shows, grey, exactly what the observer uses for the same rows.
        connections = db.list_pbs_connections()
        names = pbs_topology.display_names(connections)
        topology = {
            "columns": [[{"conn_id": self.pbs_a, "stores": [{"id": "n1", "store": "store-a"}]}]],
            "edges": [],
        }
        shown = page._datastores(topology, connections, [], names, page.load_inherit(names))["n1"]
        ds = self.datastore_of(observer.observe(NOW))
        self.assertEqual(
            (shown["gc"]["value"], shown["verify"]["value"]), (ds.gc_interval_days, ds.verify_recheck_days)
        )
        self.assertEqual(shown["gc"]["title"], t("conductor.src_pbs", name="pbs-a"))
        self.assertEqual(shown["verify"]["title"], t("conductor.src_app"))

    def test_the_page_shows_the_start_time_and_night_end_the_observer_uses(self) -> None:
        from app.services.conductor import app_defaults, page

        app_defaults.save("day", {"start_time": "17:00", "night_end": "06:00"}, "tester")
        self.addCleanup(app_defaults.reset, "day", "tester")
        cluster = db.get_cluster_by_slug("pve-berlin")
        shown = page.build(
            cluster, [{**g, "vm_name": g["name"]} for g in db.list_cluster_guests(self.cid)], None, True
        )["inherit"]
        self.assertEqual((shown["start_time"]["value"], shown["night_end"]["value"]), ("17:00", "06:00"))
        (observed,) = observer.observe(NOW).clusters
        self.assertEqual(observed.day_start, datetime(2026, 11, 27, 16, 0, tzinfo=UTC))  # 17:00 local

    def test_an_app_level_start_time_and_weekly_day_move_the_backup_day(self) -> None:
        from app.services.conductor import app_defaults

        self.addCleanup(app_defaults.reset, "day", "tester")
        (cluster,) = observer.observe(NOW).clusters
        self.assertEqual(cluster.day_start, DAY_START)  # 18:30 local, the built-in
        app_defaults.save("day", {"start_time": "17:00", "weekly_day": 2}, "tester")
        (cluster,) = observer.observe(NOW).clusters
        self.assertEqual(cluster.day_start, datetime(2026, 11, 27, 16, 0, tzinfo=UTC))
        self.assertEqual(cluster.week_start, datetime(2026, 11, 25, 16, 0, tzinfo=UTC))  # Wednesday
        db.set_conductor_cluster(self.cid, start_time="20:00")  # the cluster's own time wins
        (cluster,) = observer.observe(NOW).clusters
        self.assertEqual(cluster.day_start, datetime(2026, 11, 27, 19, 0, tzinfo=UTC))

    def test_app_level_windows_cycle_and_pull_limit_reach_the_planner(self) -> None:
        from app.services.conductor import app_defaults

        self.addCleanup(app_defaults.reset, "sync", "tester")
        rid = db.upsert_conductor_route(
            src_host="pbs-a.example.de", src_store="store-a", src_ns="", dst_host="pbs-b.example.de",
            dst_store="store-b", dst_ns="berlin",
        )  # fmt: skip
        state = observer.observe(NOW)
        route = next(r for r in state.routes if r.id == rid)
        self.assertEqual(route.longest_window_s, 61 * 3600)  # the built-in windows
        self.assertEqual(state.pulls_per_direction["pbs-a.example.de"], 1)
        app_defaults.save(
            "sync",
            {
                "windows": [{"from": [5, "10:00"], "to": [5, "12:00"]}],
                "cycle_start": [2, "12:00"],
                "pulls_per_direction": 2,
            },
            "tester",
        )
        state = observer.observe(NOW)
        route = next(r for r in state.routes if r.id == rid)
        self.assertEqual((route.longest_window_s, route.window_open), (2 * 3600, False))  # Saturday 10:00-12:00
        self.assertEqual(route.cycle_start, datetime(2026, 11, 25, 11, 0, tzinfo=UTC))  # Wednesday 12:00 local
        self.assertEqual(state.pulls_per_direction["pbs-a.example.de"], 2)
        db.set_conductor_pbs("pbs-a.example.de", pulls_per_direction=3)
        self.assertEqual(observer.observe(NOW).pulls_per_direction["pbs-a.example.de"], 3)
        # a PBS's line for the estimates: 600 Mbit/s unless the PBS says otherwise
        self.assertEqual(state.line_mbit["pbs-a.example.de"], 600)
        db.set_conductor_pbs("pbs-a.example.de", line_mbit=1000)
        self.assertEqual(observer.observe(NOW).line_mbit["pbs-a.example.de"], 1000)
        # The route's own windows win over the defaults.
        db.update_conductor_route(rid, windows=[{"from": [5, "11:00"], "to": [5, "14:00"]}])
        self.assertTrue(next(r for r in observer.observe(NOW).routes if r.id == rid).window_open)

    def test_cluster_off_plans_no_guests(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        state = observer.observe(NOW)
        self.assertEqual((state.guests, state.clusters), ((), ()))
        self.assertNotIn(f"vzdump:{self.cid}", self.calls)

    def test_estimates_from_history(self) -> None:
        for i, seconds in enumerate([100, 300, 200, 900, 400, 50]):  # the oldest (50) is the sixth
            self.event(100, NOW - timedelta(days=i + 1), duration=seconds, full=False)
        self.event(100, NOW - timedelta(days=10), duration=5000, full=True)
        self.event(100, NOW - timedelta(days=20), duration=7000, full=True)
        self.event(100, NOW - timedelta(days=9), duration=99999, full=False, status="failed")
        g = self.guest(observer.observe(NOW), 100)
        self.assertEqual((g.est_incremental_s, g.est_full_s), (300, 5000))  # median of 100,300,200,900,400
        g101 = self.guest(observer.observe(NOW), 101)
        self.assertEqual((g101.est_incremental_s, g101.est_full_s), (0, 0))

    def test_attempts_from_failures_of_the_backup_day(self) -> None:
        self.event(100, DAY_START - timedelta(minutes=5), status="failed")  # the day before
        state = observer.observe(NOW)
        self.assertEqual((self.guest(state, 100).attempts, self.guest(state, 100).needs_attention), (0, False))
        self.event(100, DAY_START + timedelta(hours=1), status="failed")
        observer.invalidate()  # a sync stored new backups
        g = self.guest(observer.observe(NOW), 100)
        self.assertEqual((g.attempts, g.needs_attention), (1, False))
        self.event(100, DAY_START + timedelta(hours=2), status="failed")
        observer.invalidate()
        g = self.guest(observer.observe(NOW), 100)
        self.assertEqual((g.attempts, g.needs_attention), (2, True))

    def test_bitmap_lost_after_qmstop_task(self) -> None:
        last = NOW - timedelta(hours=10)
        self.snapshot(self.pbs_a, "store-a", "vm/100", last)
        self.assertTrue(self.guest(observer.observe(NOW), 100).bitmap_intact)
        self.power = PowerTasks({100: last + timedelta(hours=1)}, NOW - timedelta(days=30))
        self.assertFalse(self.guest(observer.observe(NOW), 100).bitmap_intact)
        self.power = PowerTasks({100: last - timedelta(hours=1)}, NOW - timedelta(days=30))
        self.assertTrue(self.guest(observer.observe(NOW), 100).bitmap_intact)

    def test_bitmap_unknown_is_lost(self) -> None:
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(hours=10))
        self.power = observer.APIError("403")
        self.assertFalse(self.guest(observer.observe(NOW), 100).bitmap_intact)
        # A task list that does not reach back to the last backup cannot tell.
        self.power = PowerTasks({}, NOW - timedelta(hours=1))
        self.assertFalse(self.guest(observer.observe(NOW), 100).bitmap_intact)
        # No backup on the target at all: nothing to be incremental to.
        self.power = PowerTasks({}, NOW - timedelta(days=30))
        self.assertFalse(self.guest(observer.observe(NOW), 101).bitmap_intact)

    # --- snapshots and history ---

    def test_snaps_include_groups_of_unknown_guests(self) -> None:
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        at = NOW - timedelta(hours=3)
        self.snapshot(self.pbs_a, "store-a", "vm/777", at)
        state = observer.observe(NOW)
        (snap,) = state.snaps[("pbs-a.example.de", "store-a", "", "vm/777")]
        self.assertEqual(snap.time, at)

    def test_snap_state_from_events_and_tasks(self) -> None:
        at = NOW - timedelta(hours=10)
        verify = self.upid("pbsa", "verify_group", at + timedelta(hours=2))
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, verify_state="ok", verify_upid=verify)
        self.snapshot(self.pbs_a_again, "store-a", "vm/100", at)  # the second registration lists it too
        self.event(100, at, encrypted=True, verify="ok", duration=600, locations=["pbs:pbs-a/store-a"])
        self.history(self.pbs_a, "backup", "store-a", "vm/100", at, 20, True)
        db.upsert_pbs_tasks(
            self.pbs_a,
            [
                {
                    "upid": verify,
                    "kind": "verify",
                    "store": "store-a",
                    "ns": "",
                    "group": "vm/100",
                    "started": at + timedelta(hours=2),
                    "ended": at + timedelta(hours=2, minutes=30),
                    "ok": True,
                }
            ],
        )
        (snap,) = observer.observe(NOW).snaps[("pbs-a.example.de", "store-a", "", "vm/100")]
        self.assertEqual(snap.ended, at + timedelta(minutes=20))
        self.assertEqual(snap.verified, at + timedelta(hours=2, minutes=30))
        self.assertTrue(snap.encrypted)

    # --- where a snapshot was verified (a pull copies the source's verification) ---

    def offsite_setup(self) -> tuple:
        db.upsert_conductor_route(
            src_host="pbs-a.example.de",
            src_store="store-a",
            src_ns="",
            dst_host="pbs-b.example.de",
            dst_store="store-b",
            dst_ns="",
            remote_name="a",
        )
        db.set_conductor_datastore("pbs-b.example.de", "store-b", mode="dry_run")
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        # Each PBS's own node name comes from the tasks listed on it.
        self.history(self.pbs_b, "gc", "store-b", "", NOW - timedelta(days=2), 10, True)
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=2), 10, True)
        return ("pbs-b.example.de", "store-b", "", "vm/100"), ("pbs-a.example.de", "store-a", "", "vm/100")

    def test_pulled_copy_with_the_sources_verification_is_not_verified(self) -> None:
        offsite, _ = self.offsite_setup()
        at = NOW - timedelta(days=1)
        source_verify = self.upid("pbsa", "verify_group", at + timedelta(hours=1))
        self.snapshot(self.pbs_b, "store-b", "vm/100", at, verify_state="ok", verify_upid=source_verify)
        (snap,) = observer.observe(NOW).snaps[offsite]
        self.assertIsNone(snap.verified)

    def test_copy_verified_on_its_own_pbs(self) -> None:
        offsite, _ = self.offsite_setup()
        at = NOW - timedelta(days=1)
        local = self.upid("pbsb", "verify_group", at + timedelta(hours=3))
        self.snapshot(self.pbs_b, "store-b", "vm/100", at, verify_state="ok", verify_upid=local)
        (snap,) = observer.observe(NOW).snaps[offsite]
        self.assertEqual(snap.verified, at + timedelta(hours=3))  # the task's start (its end is not stored)

    def test_missing_verify_upid_on_a_pull_target_and_on_a_backup_target(self) -> None:
        offsite, primary = self.offsite_setup()
        at = NOW - timedelta(days=1)
        self.snapshot(self.pbs_b, "store-b", "vm/100", at, verify_state="ok")
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, verify_state="ok")
        state = observer.observe(NOW)
        self.assertIsNone(state.snaps[offsite][0].verified)
        self.assertEqual(state.snaps[primary][0].verified, at)

    def test_failed_verification_is_not_verified(self) -> None:
        _, primary = self.offsite_setup()
        at = NOW - timedelta(days=1)
        self.snapshot(
            self.pbs_a,
            "store-a",
            "vm/100",
            at,
            verify_state="failed",
            verify_upid=self.upid("pbsa", "verify_group", at + timedelta(hours=1)),
        )
        self.assertIsNone(observer.observe(NOW).snaps[primary][0].verified)

    def test_verify_provenance_rule(self) -> None:
        upid = self.upid("pbsb", "verify", NOW)
        self.assertEqual(observer.upid_node(upid), "pbsb")
        self.assertIsNone(observer.upid_node("garbage"))
        self.assertTrue(observer.verified_here("ok", upid, "pbsb", pull_target=True))
        self.assertFalse(observer.verified_here("ok", upid, "pbsa", pull_target=False))
        self.assertFalse(observer.verified_here("ok", upid, None, pull_target=True))
        self.assertTrue(observer.verified_here("ok", None, "pbsb", pull_target=False))
        self.assertFalse(observer.verified_here(None, upid, "pbsb", pull_target=False))
        self.assertEqual(observer.pbs_nodes({"h": [upid, upid, self.upid("x", "gc", NOW)]}), {"h": "pbsb"})

    # --- a backup in progress ---

    def test_unfinished_snapshot_of_a_running_backup(self) -> None:
        started = NOW - timedelta(minutes=20)
        self.snapshot(self.pbs_a, "store-a", "vm/100", started, finished=False, verify_state="ok")
        self.running["pbs-a.example.de"] = [self.task("backup", "store-a", "vm/100", started=started)]
        state = observer.observe(NOW)
        (snap,) = state.snaps[("pbs-a.example.de", "store-a", "", "vm/100")]
        self.assertEqual((snap.time, snap.ended, snap.verified), (started, None, None))
        self.assertEqual([(t.kind, t.group) for t in state.tasks], [("backup", "vm/100")])

    def test_running_backup_without_a_stored_snapshot_yet(self) -> None:
        started = NOW - timedelta(minutes=5)
        self.running["pbs-a.example.de"] = [self.task("backup", "store-a", "vm/100", started=started)]
        state = observer.observe(NOW)
        self.assertEqual(
            state.snaps[("pbs-a.example.de", "store-a", "", "vm/100")], (Snap(started, None, None, False),)
        )

    def test_snap_without_details(self) -> None:
        at = NOW - timedelta(hours=10)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at)
        (snap,) = observer.observe(NOW).snaps[("pbs-a.example.de", "store-a", "", "vm/100")]
        # Finished, end unknown: it ends at its own time (None means in progress only).
        self.assertEqual((snap.ended, snap.verified, snap.encrypted), (at, None, False))

    def test_last_runs_ignore_failed_tasks(self) -> None:
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        key = ("pbs-a.example.de", "store-a", "", "vm/100")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=3))
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=3), 60, True)
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=1), 60, False)
        self.history(self.pbs_a, "prune", "store-a", "vm/100", NOW - timedelta(days=2), 1, True)
        self.history(self.pbs_a, "prune", "store-a", "vm/100", NOW - timedelta(hours=5), 1, False)
        obs = observer.observe_full(NOW)
        ds = {d.key: d for d in obs.state.datastores}[("pbs-a.example.de", "store-a")]
        self.assertEqual(ds.last_gc_end, NOW - timedelta(days=3) + timedelta(minutes=60))
        self.assertEqual(obs.state.last_prune[key], NOW - timedelta(days=2))
        self.assertEqual(obs.gc_est_s[("pbs-a.example.de", "store-a")], 3600)
        self.assertEqual(obs.state.not_before[("prune", key)], NOW - timedelta(hours=5) + timedelta(minutes=1, hours=1))

    def test_sync_history_for_the_offsite_group(self) -> None:
        rid = db.upsert_conductor_route(
            src_host="pbs-a.example.de",
            src_store="store-a",
            src_ns="",
            dst_host="pbs-b.example.de",
            dst_store="store-b",
            dst_ns="berlin",
        )
        db.set_conductor_cluster(self.cid, default_offsite_route=rid)
        offsite = ("pbs-b.example.de", "store-b", "berlin", "vm/100")
        self.history(self.pbs_b, "sync", "store-b", "", NOW - timedelta(days=2), 30, True, ns="berlin")
        self.history(self.pbs_b, "sync", "store-b", "", NOW - timedelta(hours=6), 30, False, ns="berlin")
        self.history(self.pbs_b, "sync", "store-b", "", NOW - timedelta(hours=3), 30, False, ns="berlin")
        self.history(self.pbs_b, "sync", "store-b", "", NOW - timedelta(days=1), 30, True, ns="other")
        state = observer.observe(NOW)
        self.assertEqual(state.last_sync[offsite], NOW - timedelta(days=2) + timedelta(minutes=30))
        self.assertEqual(state.not_before[("sync", offsite)], NOW - timedelta(hours=3) + timedelta(minutes=30, hours=2))
        self.assertEqual(dict(state.sync_est_s), {})  # a namespace pull says nothing per group

    def test_running_sync_carries_its_source(self) -> None:
        db.upsert_conductor_route(
            src_host="pbs-a.example.de",
            src_store="store-a",
            src_ns="",
            dst_host="pbs-b.example.de",
            dst_store="store-b",
            dst_ns="berlin",
            remote_name="berlin",
        )
        db.set_conductor_datastore("pbs-b.example.de", "store-b", mode="dry_run")
        self.running["pbs-b.example.de"] = [
            self.task("sync", "store-b", ns="berlin", remote="berlin", remote_store="store-a")
        ]
        (sync,) = [t for t in observer.observe(NOW).tasks if t.kind == "sync"]
        self.assertEqual(
            (sync.ds, sync.ns, sync.src), (("pbs-b.example.de", "store-b"), "berlin", ("pbs-a.example.de", "store-a"))
        )

    def test_running_sync_carries_the_source_datastore_it_reads_not_another_route_of_the_remote(self) -> None:
        for store in ("store-other", "store-a"):  # two routes of one remote into one target datastore
            db.upsert_conductor_route(src_host="pbs-a.example.de", src_store=store, src_ns="",
                                      dst_host="pbs-b.example.de", dst_store="store-b", dst_ns="berlin",
                                      remote_name="berlin")  # fmt: skip
        db.set_conductor_datastore("pbs-b.example.de", "store-b", mode="dry_run")
        self.running["pbs-b.example.de"] = [
            self.task("sync", "store-b", ns="berlin", remote="berlin", remote_store="store-a")
        ]
        (sync,) = [t for t in observer.observe(NOW).tasks if t.kind == "sync"]
        self.assertEqual(sync.src, ("pbs-a.example.de", "store-a"))

    def test_failing_cluster_does_not_stop_the_others(self) -> None:
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        self.running["pbs-a.example.de"] = [self.task("gc", "store-a")]
        with mock.patch.object(observer, "_observe_cluster", side_effect=RuntimeError("boom")):
            with self.assertLogs(observer.logger, "ERROR"):
                state = observer.observe(NOW)
            with self.assertNoLogs(observer.logger, "ERROR"):  # the same failure: logged once
                observer.observe(NOW + timedelta(minutes=1))
        self.assertEqual([t.kind for t in state.tasks], ["gc"])

    # --- fix round 1 ---

    def test_backups_of_one_vmid_in_two_clusters_stay_apart(self) -> None:
        db.finalize_cluster_registration(
            {
                "cluster_slug": "pve-hamburg",
                "api_user": "u@pve",
                "token_id": "t",
                "token_secret": "s",
                "fingerprint": "",
            }
        )
        db.sync_cluster_inventory(
            self.other,
            [{"name": "hh1", "status": "online"}],
            [{"node_name": "hh1", "vmid": 100, "name": "hh100", "backup_kind": "daily", "last_backup_at": None}],
        )
        db.replace_pve_pbs_targets(
            self.other,
            [{"storage_id": "pbs-a", "server": "pbs-a.example.de", "fingerprint": "", "datastore": "store-a",
              "namespace": "hamburg", "pbs_id": self.pbs_a_again}],
        )  # fmt: skip
        db.set_conductor_cluster(self.other, mode="dry_run", default_storage="pbs-a")
        started = NOW - timedelta(minutes=10)
        self.vzdump_of = {
            self.cid: {100: {"node": "pve1", "upid": "UPID:pve1:a", "started_at": started}},
            self.other: {100: {"node": "hh1", "upid": "UPID:hh1:b", "started_at": started}},
        }
        self.running["pbs-a.example.de"] = [  # Hamburg's writer listed first
            self.task("backup", "store-a", "vm/100", ns="hamburg", started=started + timedelta(seconds=5), upid="W-HH"),
            self.task("backup", "store-a", "vm/100", started=started + timedelta(seconds=3), upid="W-BER"),
        ]
        backups = sorted((t.cluster_id, t.ns, t.upid) for t in observer.observe(NOW).tasks if t.kind == "backup")
        self.assertEqual(backups, [(self.cid, "", "UPID:pve1:a"), (self.other, "hamburg", "UPID:hh1:b")])

    def test_a_writer_older_than_the_vzdump_is_another_backup(self) -> None:
        started = NOW - timedelta(minutes=10)
        self.vzdump = {100: {"node": "pve1", "upid": "UPID:pve1:a", "started_at": started}}
        self.running["pbs-a.example.de"] = [
            self.task("backup", "store-a", "vm/100", started=started - timedelta(hours=1))
        ]
        backups = [t for t in observer.observe(NOW).tasks if t.kind == "backup"]
        self.assertEqual(len(backups), 2)

    def test_stored_history_is_read_again_only_when_a_sync_stored_something(self) -> None:
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(hours=3))
        heavy = ("list_pbs_tasks", "list_pbs_snapshots", "list_snapshot_states", "list_backup_durations")
        spies = {name: mock.patch.object(db, name, wraps=getattr(db, name)) for name in heavy}
        counts = {name: spy.start() for name, spy in spies.items()}
        for spy in spies.values():
            self.addCleanup(spy.stop)

        def calls() -> list[int]:
            return [counts[name].call_count for name in heavy]

        observer.observe(NOW)
        self.assertEqual(calls(), [1, 1, 1, 1])
        observer.observe(NOW + timedelta(minutes=1))
        self.assertEqual(calls(), [1, 1, 1, 1])  # same generation: from the cache
        db.update_pbs_sync_status(self.pbs_a, True, "")
        observer.observe(NOW + timedelta(minutes=2))
        self.assertEqual(calls(), [2, 2, 2, 2])  # a sync stored something
        with mock.patch.object(observer, "STORED_TTL_S", 0.0):
            observer.observe(NOW + timedelta(minutes=3))
        self.assertEqual(calls(), [3, 3, 3, 3])  # safety TTL

    def test_unfinished_snapshot_without_a_running_backup_has_ended(self) -> None:
        key = ("pbs-a.example.de", "store-a", "", "vm/100")
        at = NOW - timedelta(hours=2)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, finished=False)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at - timedelta(days=1), finished=False)
        self.history(self.pbs_a, "backup", "store-a", "vm/100", at, 40, True)
        snaps = observer.observe(NOW).snaps[key]
        # It finished since the last sync: the PBS task's end, else its own time.
        self.assertEqual([s.ended for s in snaps], [at - timedelta(days=1), at + timedelta(minutes=40)])

    def test_unfinished_snapshot_of_a_failed_backup_is_no_backup(self) -> None:
        key = ("pbs-a.example.de", "store-a", "", "vm/100")
        at = NOW - timedelta(hours=2)
        earlier = at - timedelta(days=1)
        self.snapshot(self.pbs_a, "store-a", "vm/100", earlier, finished=True)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, finished=False)
        self.history(self.pbs_a, "backup", "store-a", "vm/100", at, 40, False)
        self.assertEqual([s.time for s in observer.observe(NOW).snaps[key]], [earlier])

    def test_unfinished_snapshot_with_a_failed_and_a_good_task_still_counts(self) -> None:
        key = ("pbs-a.example.de", "store-a", "", "vm/100")
        at = NOW - timedelta(hours=2)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, finished=False)
        self.history(self.pbs_a, "backup", "store-a", "vm/100", at, 5, False, ns="")
        db.upsert_pbs_tasks(
            self.pbs_a,
            [
                {
                    "upid": self.upid(self.node_of(self.pbs_a), "backup", at, "store-a::vm/100-retry"),
                    "kind": "backup", "store": "store-a", "ns": "", "group": "vm/100",
                    "started": at + timedelta(seconds=30), "ended": at + timedelta(minutes=30), "ok": True,
                }
            ],
        )  # fmt: skip
        (snap,) = observer.observe(NOW).snaps[key]
        self.assertEqual(snap.ended, at + timedelta(minutes=30))

    def test_unfinished_snapshot_on_an_unreadable_pbs_stays_in_progress(self) -> None:
        self.unreachable.add("pbs-a.example.de")
        at = NOW - timedelta(hours=2)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, finished=False)
        (snap,) = observer.observe(NOW).snaps[("pbs-a.example.de", "store-a", "", "vm/100")]
        self.assertIsNone(snap.ended)

    def test_unfinished_copy_in_a_pulled_namespace_is_no_copy(self) -> None:
        """What an aborted pull left behind (a snapshot directory without a manifest) is listed unfinished: it
        stays in progress, with no pull running too, until a listing shows it finished."""
        offsite, _ = self.offsite_setup()
        at = NOW - timedelta(hours=14)
        earlier = at - timedelta(days=1)
        self.snapshot(self.pbs_b, "store-b", "vm/100", earlier, finished=True)
        self.snapshot(self.pbs_b, "store-b", "vm/100", at, finished=False)
        snaps = observer.observe(NOW).snaps[offsite]
        self.assertEqual([(s.time, s.ended is None) for s in snaps], [(earlier, False), (at, True)])

    def test_in_progress_snapshot_does_not_count_for_the_bitmap(self) -> None:
        started = NOW - timedelta(minutes=20)
        self.running["pbs-a.example.de"] = [self.task("backup", "store-a", "vm/100", started=started)]
        self.assertFalse(self.guest(observer.observe(NOW), 100).bitmap_intact)

    def test_same_node_name_on_both_ends_needs_a_local_verify(self) -> None:
        self.node_names = {self.pbs_a: "pbs", self.pbs_b: "pbs"}
        offsite, _ = self.offsite_setup()
        at = NOW - timedelta(days=1)
        self.snapshot(self.pbs_b, "store-b", "vm/100", at, verify_state="ok",
                      verify_upid=self.upid("pbs", "verify_group", at + timedelta(minutes=30)))  # fmt: skip
        self.assertIsNone(observer.observe(NOW).snaps[offsite][0].verified)
        self.history(self.pbs_b, "sync", "store-b", "", at + timedelta(hours=1), 30, True)  # the copy arrives
        self.history(self.pbs_b, "verify", "store-b", "vm/100", at + timedelta(hours=2), 15, True)
        observer.invalidate()
        self.assertEqual(observer.observe(NOW).snaps[offsite][0].verified, at + timedelta(hours=2, minutes=15))

    def test_a_verify_is_guessed_by_the_open_snapshots_size_and_the_datastores_pace(self) -> None:
        _, primary = self.offsite_setup()
        gb = 1024**3
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=2), size_bytes=200 * gb)
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1), size_bytes=100 * gb)
        self.history(self.pbs_a, "verify", "store-a", "vm/100", NOW - timedelta(days=5), 283, True)
        state = observer.observe_full(NOW).state
        self.assertEqual([s.size for s in state.snaps[primary]], [200 * gb, 100 * gb])
        self.assertEqual(state.verify_est_s[primary], 283 * 60)  # no pace measured yet: the last verify's time
        self.assertEqual(state.verify_est_bytes[primary], 100 * gb)  # the newest open one, read whole
        # an own verify of another group there read 50 GB in 500 s: 10 s per GB
        started = NOW - timedelta(days=3)
        task = db.record_own_task(pbs_host="pbs-a.example.de", store="store-a", grp="vm/999", kind="verify",
                                  upid="UPID:pbs:v", started_at=started, ended_at=started + timedelta(seconds=500),
                                  ok=True)  # fmt: skip
        db.note_own_task_estimate(task, 50 * gb)
        observer.reset()
        observer.invalidate()
        state = observer.observe_full(NOW).state
        # the newest in full (1000 s) and the measured 70 s for the other one - as bytes at the pace: 7 GB
        self.assertAlmostEqual(state.verify_est_bytes[primary], 107 * gb, delta=2)
        self.assertAlmostEqual(state.verify_est_s[primary], 1070, delta=1)

    def test_the_snapshots_a_verify_checks_are_stored_with_its_task(self) -> None:
        started = NOW - timedelta(minutes=5)
        task = db.record_own_task(pbs_host="pbs-a.example.de", store="store-a", grp="vm/100", kind="verify",
                                  upid="UPID:pbs:count", started_at=started)  # fmt: skip
        self.assertIsNone(db.own_task_snapshots("UPID:pbs:count"))  # not counted: not known
        db.note_own_task_snapshots(task, 5)
        self.assertEqual(db.own_task_snapshots("UPID:pbs:count"), 5)
        self.assertIsNone(db.own_task_snapshots("UPID:pbs:foreign"))  # not ours

    def test_what_a_verify_read_per_archive_is_found_by_the_groups_next_verify(self) -> None:
        def verify(upid: str, at: datetime, ok: bool | None, grp: str = "vm/100") -> int:
            return db.record_own_task(pbs_host="pbs-a.example.de", store="store-a", grp=grp, kind="verify", upid=upid,
                                      started_at=at, ended_at=None if ok is None else at + timedelta(hours=1),
                                      ok=ok)  # fmt: skip

        first = verify("UPID:pbs:one", NOW - timedelta(days=9), True)
        verify("UPID:pbs:cut", NOW - timedelta(days=3), False)  # a failed one read nothing to go by
        verify("UPID:pbs:other", NOW - timedelta(days=2), True, grp="vm/200")
        verify("UPID:pbs:now", NOW - timedelta(minutes=5), None)
        found = db.verify_before("UPID:pbs:now")
        self.assertEqual((found["id"], found["upid"], found["data"]), (first, "UPID:pbs:one", None))  # not read yet
        db.note_own_task_verify_data(first, {"drive-scsi1.img.fidx": 5 * 1024**4})
        self.assertEqual(db.verify_before("UPID:pbs:now")["data"], {"drive-scsi1.img.fidx": 5 * 1024**4})
        self.assertIsNone(db.verify_before("UPID:pbs:one"))  # none before the first
        self.assertIsNone(db.verify_before("UPID:pbs:foreign"))  # not ours

    def test_verify_duration_and_next_window_come_from_the_database_every_tick(self) -> None:
        # What a verify's wait for a write of its group needs (planner.verify_wait): survives a restart.
        _, primary = self.offsite_setup()
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))
        self.history(self.pbs_a, "verify", "store-a", "vm/100", NOW - timedelta(hours=20), 283, True)
        for _ in range(2):  # a restart forgets everything in memory
            observer.reset()
            observer.invalidate()
            state = observer.observe_full(NOW).state
            self.assertEqual(state.verify_est_s[primary], 283 * 60)
            (route,) = state.routes
            self.assertEqual(route.next_open is None, route.window_open)
            if route.next_open is not None:
                self.assertGreater(route.next_open, NOW)

    def test_verify_waits_for_a_listing_with_verification(self) -> None:
        # Datastore duties only: with the cluster in dry run, vm/100 is due and its
        # chosen backup holds back any verify of its group (planner rule since task 10).
        db.set_conductor_cluster(self.cid, mode="off")
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=1), 10, True)  # no GC due to outrank it
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        key = ("pbs-a.example.de", "store-a", "", "vm/100")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=2))
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pbs_snapshots SET verify_listed = FALSE")  # stored before the upgrade
            conn.commit()
        with self.assertLogs(observer.logger, "INFO") as logs:
            obs = observer.observe_full(NOW)
        self.assertIn(("pbs-a.example.de", "store-a"), obs.verify_not_ready)
        self.assertGreater(obs.state.not_before[("verify", key)], NOW)
        self.assertEqual(len([line for line in logs.output if "not read yet" in line]), 1)
        self.assertNotIn("start_verify", [a.kind for a in plan(obs.state)])
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))  # relisted
        observer.invalidate()
        obs = observer.observe_full(NOW)
        self.assertEqual(obs.verify_not_ready, frozenset())
        self.assertIn("start_verify", [a.kind for a in plan(obs.state)])

    def test_the_clusters_of_a_finished_round_are_known_until_a_reset(self) -> None:
        observer.reset()
        self.assertEqual(observer.observed_clusters(), frozenset())
        db.set_conductor_cluster(self.cid, mode="dry_run")
        observer.observe_full(NOW)
        self.assertIn(self.cid, observer.observed_clusters())
        observer.reset()
        self.assertEqual(observer.observed_clusters(), frozenset())

    # --- fix round 2 ---

    def stale(self, pbs_id: int) -> None:
        """This registration's rows were stored before the verification was listed."""
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pbs_snapshots SET verify_listed = FALSE WHERE pbs_id = %s", (pbs_id,))
            conn.commit()

    def test_verification_unknown_per_row_not_per_datastore(self) -> None:
        # Datastore duties only: with the cluster in dry run, vm/100 is due and its
        # chosen backup holds back any verify of its group (planner rule since task 10).
        db.set_conductor_cluster(self.cid, mode="off")
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=1), 10, True)  # no GC due to outrank it
        db.set_conductor_datastore("pbs-a.example.de", "store-a", mode="dry_run")
        at = NOW - timedelta(days=2)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at)  # resynced: listed, not verified
        self.snapshot(self.pbs_a_again, "store-a", "vm/200", at, ns="hamburg")
        self.stale(self.pbs_a_again)  # the other registration has not resynced yet
        obs = observer.observe_full(NOW)
        fresh, old = ("pbs-a.example.de", "store-a", "", "vm/100"), ("pbs-a.example.de", "store-a", "hamburg", "vm/200")
        self.assertNotIn(("verify", fresh), obs.state.not_before)
        self.assertGreater(obs.state.not_before[("verify", old)], NOW)
        self.assertEqual(obs.verify_not_ready, frozenset({("pbs-a.example.de", "store-a")}))  # "some groups"
        verifies = [(a.ns, a.group) for a in plan(obs.state) if a.kind == "start_verify"]
        self.assertEqual(verifies, [("", "vm/100")])

    def test_registration_choice_prefers_the_listed_row(self) -> None:
        key = ("pbs-a.example.de", "store-a", "", "vm/100")
        at = NOW - timedelta(days=1)
        verify = self.upid("pbsa", "verify_group", at + timedelta(hours=1))
        self.snapshot(self.pbs_a, "store-a", "vm/100", at)  # first registration: stale, no verification
        self.stale(self.pbs_a)
        self.snapshot(self.pbs_a_again, "store-a", "vm/100", at, verify_state="ok", verify_upid=verify)
        obs = observer.observe_full(NOW)
        self.assertEqual(obs.state.snaps[key][0].verified, at + timedelta(hours=1))
        self.assertNotIn(("verify", key), obs.state.not_before)

    def test_registration_choice_prefers_the_newer_sync(self) -> None:
        key = ("pbs-a.example.de", "store-a", "", "vm/100")
        at = NOW - timedelta(days=1)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, verify_state="ok",
                      verify_upid=self.upid("pbsa", "verify_group", at + timedelta(hours=1)))  # fmt: skip
        self.snapshot(self.pbs_a_again, "store-a", "vm/100", at, verify_state="failed",
                      verify_upid=self.upid("pbsa", "verify_group", at + timedelta(hours=5)))  # fmt: skip
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE pbs_connections SET last_sync_at = %s WHERE id = %s", (NOW - timedelta(hours=2), self.pbs_a)
            )
            cur.execute("UPDATE pbs_connections SET last_sync_at = %s WHERE id = %s", (NOW, self.pbs_a_again))
            conn.commit()
        obs = observer.observe_full(NOW)
        self.assertIsNone(obs.state.snaps[key][0].verified)
        self.assertIn(at, obs.verify_failed[key])

    def test_a_pull_that_began_before_the_snapshot_was_complete_did_not_copy_it(self) -> None:
        self.node_names = {self.pbs_a: "pbs", self.pbs_b: "pbs"}
        offsite, _ = self.offsite_setup()
        at = NOW - timedelta(days=1)
        self.snapshot(self.pbs_b, "store-b", "vm/100", at, verify_state="ok",
                      verify_upid=self.upid("pbs", "verify_group", at + timedelta(hours=3)))  # fmt: skip
        self.history(self.pbs_b, "backup", "store-b", "vm/100", at, 20, True)  # complete at +20 min
        self.history(self.pbs_b, "sync", "store-b", "", at + timedelta(minutes=10), 30, True)  # began too early
        self.history(self.pbs_b, "sync", "store-b", "", at + timedelta(minutes=20), 40, True)  # copies it: arrives +60
        self.history(self.pbs_b, "verify", "store-b", "vm/100", at + timedelta(minutes=50), 5, True)  # before arrival
        observer.invalidate()
        self.assertIsNone(observer.observe(NOW).snaps[offsite][0].verified)
        self.history(self.pbs_b, "verify", "store-b", "vm/100", at + timedelta(minutes=60), 5, True)  # at arrival
        observer.invalidate()
        self.assertEqual(observer.observe(NOW).snaps[offsite][0].verified, at + timedelta(minutes=65))

    def test_failed_verification_is_reported_with_its_time(self) -> None:
        at = NOW - timedelta(days=1)
        upid = self.upid("pbsa", "verify_group", at + timedelta(hours=1))
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, verify_state="failed", verify_upid=upid)
        obs = observer.observe_full(NOW)
        self.assertEqual(
            obs.verify_failed[("pbs-a.example.de", "store-a", "", "vm/100")], {at: at + timedelta(hours=1)}
        )

    # --- stage 2: what Backup Sentinel did itself, the switches, the datastore's maintenance mode ---

    A = ("pbs-a.example.de", "store-a")

    def own(self, kind: str, started: datetime, minutes: int | None, ok: bool | None = True, **kw) -> int:
        return db.record_own_task(
            pbs_host=self.A[0],
            store=self.A[1],
            kind=kind,
            started_at=started,
            ended_at=started + timedelta(minutes=minutes) if minutes is not None else None,
            ok=ok if minutes is not None else None,
            **kw,
        )

    def test_a_running_task_with_an_own_upid_is_ours(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        mine = self.upid("pbsa", "verify_group", NOW - timedelta(minutes=5), "store-a:/vm/100")
        self.own("verify", NOW - timedelta(minutes=5), None, ns="", grp="vm/100", upid=mine)
        self.running["pbs-a.example.de"] = [
            self.task("verify", "store-a", "vm/100", started=NOW - timedelta(minutes=5), upid=mine),
            self.task("gc", "store-a", upid=self.upid("pbsa", "garbage_collection", NOW, "store-a")),
        ]
        ours = {t.kind: t.ours for t in observer.observe(NOW).tasks}
        self.assertEqual(ours, {"verify": True, "gc": False})

    def test_an_own_gc_that_just_ended_moves_last_gc_end(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.assertIsNone(self.datastore_of(observer.observe(NOW)).last_gc_end)
        self.own("gc", NOW - timedelta(minutes=65), 60, upid=self.upid("pbsa", "garbage_collection", NOW, "store-a"))
        # Own tasks are read every tick, not with the stored part (no sync stored anything).
        obs = observer.observe_full(NOW + timedelta(minutes=1))
        self.assertEqual(self.datastore_of(obs.state).last_gc_end, NOW - timedelta(minutes=5))
        self.assertEqual(obs.gc_est_s[self.A], 3600)
        self.assertNotIn("start_gc", [a.kind for a in plan(obs.state)])

    def test_the_gc_status_fills_in_when_the_history_has_no_gc(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.gc_status[self.A] = NOW - timedelta(days=2)
        self.assertEqual(self.datastore_of(observer.observe(NOW)).last_gc_end, NOW - timedelta(days=2))
        observer.observe(NOW + timedelta(minutes=1))
        self.assertEqual(len([c for c in self.calls if c.startswith("gc_status:")]), 1)  # cached with the stored part
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=1), 10, True)
        observer.invalidate()
        self.calls.clear()
        ds = self.datastore_of(observer.observe(NOW))
        self.assertEqual(ds.last_gc_end, NOW - timedelta(days=1) + timedelta(minutes=10))
        self.assertNotIn(f"gc_status:{self.pbs_a}:store-a", self.calls)  # the history has one: not asked

    def test_an_own_prune_moves_last_prune(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        key = (*self.A, "", "vm/100")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))
        self.history(self.pbs_a, "prune", "store-a", "vm/100", NOW - timedelta(days=2), 1, True)
        self.own("prune", NOW - timedelta(minutes=10), 0, ns="", grp="vm/100")  # synchronous: no UPID
        self.assertEqual(observer.observe(NOW).last_prune[key], NOW - timedelta(minutes=10))

    def test_a_failed_own_prune_the_history_shows_too_counts_once(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        key = (*self.A, "", "vm/100")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))
        start = NOW - timedelta(hours=2)
        self.own("prune", start, 1, ok=False, ns="", grp="vm/100")
        self.history(self.pbs_a, "prune", "store-a", "vm/100", start + timedelta(seconds=1), 1, False)
        until = observer.observe(NOW).not_before[("prune", key)]
        # One failure, not two; both finished: PBS's row (ended a second later) stands.
        self.assertEqual(until, start + timedelta(seconds=1, minutes=1) + timedelta(hours=1))

    def verify_setup(self) -> tuple:
        """Datastore duties only on store-a (no GC due), PBS node "pbsa" known from its history."""
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=1), 10, True)
        return (*self.A, "", "vm/100")

    def answer(self, at: datetime, state: str | None = None, upid: str | None = None) -> dict:
        return {"backup_time": _ts(at), "verify_state": state, "verify_upid": upid}

    def own_verify(self, started: datetime, minutes: int, ok: bool = True, **kw) -> str:
        mine = self.upid("pbsa", "verify_group", started, "store-a:/vm/100")
        self.own("verify", started, minutes, ok=ok, ns="", grp="vm/100", upid=mine, **kw)
        return mine

    def test_an_own_verify_marks_the_groups_snapshots_verified_here(self) -> None:
        key = self.verify_setup()
        one, two, pulled = NOW - timedelta(days=3), NOW - timedelta(days=2), NOW - timedelta(minutes=20)
        for at in (one, two, pulled):
            self.snapshot(self.pbs_a, "store-a", "vm/100", at)
        mine = self.own_verify(NOW - timedelta(minutes=30), 20)
        # The third arrived during the verify: PBS shows it without our verification.
        self.fresh[(*self.A, "", "vm/100")] = [self.answer(one, "ok", mine), self.answer(two, "ok", mine),
                                               self.answer(pulled)]  # fmt: skip
        obs = observer.observe_full(NOW)
        end = NOW - timedelta(minutes=10)
        self.assertEqual({s.time: s.verified for s in obs.state.snaps[key]}, {one: end, two: end, pulled: None})
        self.assertEqual(obs.verify_mismatch, frozenset())
        self.assertNotIn(("verify", key), obs.state.not_before)  # the third is simply due again

    def test_a_snapshot_an_own_verify_found_failed_is_reported_corrupt(self) -> None:
        key = self.verify_setup()
        bad, good, old = NOW - timedelta(days=2), NOW - timedelta(days=1), NOW - timedelta(days=5)
        other = self.upid("pbsb", "verify_group", NOW - timedelta(days=3))  # someone else's verify
        for at in (bad, good, old):
            self.snapshot(self.pbs_a, "store-a", "vm/100", at)
        mine = self.own_verify(NOW - timedelta(minutes=30), 20, ok=False)
        self.fresh[(*self.A, "", "vm/100")] = [self.answer(bad, "failed", mine), self.answer(good, "ok", mine),
                                               self.answer(old, "failed", other)]  # fmt: skip
        obs = observer.observe_full(NOW)
        self.assertEqual(obs.verify_corrupt, frozenset({(key, bad)}))  # only what the OWN verify found

    def test_a_failed_own_verify_holds_its_unchanged_group_from_the_database_until_a_snapshot_comes(self) -> None:
        key = self.verify_setup()
        old = NOW - timedelta(days=2)
        self.snapshot(self.pbs_a, "store-a", "vm/100", old)
        mine = self.own_verify(NOW - timedelta(hours=30), 20, ok=False)  # long past its back-off
        task = next(r["id"] for r in db.list_own_tasks(NOW - timedelta(days=2)) if r["upid"] == mine)
        db.note_own_task_log(task, "failed", [_ts(old)])  # what the settle kept: the group as PBS listed it
        self.fresh[key] = [self.answer(old)]
        obs = observer.observe_full(NOW)
        self.assertEqual(obs.state.verify_unchanged, frozenset({key}))
        self.assertEqual(observer.verify_unchanged(), frozenset({key}))
        self.assertLessEqual(
            obs.state.not_before.get(("verify", key), NOW), NOW
        )  # the back-off is over: the rule holds it
        self.assertFalse([a for a in plan(obs.state) if a.kind == "start_verify"])
        observer.reset()  # a restart: the rule comes from the database again
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(hours=2))  # a new backup
        obs = observer.observe_full(NOW)
        self.assertEqual(obs.state.verify_unchanged, frozenset())

    def test_an_own_verify_without_effect_marks_nothing_and_holds_the_group(self) -> None:
        key = self.verify_setup()
        ok_at, failed_at = NOW - timedelta(days=11), NOW - timedelta(days=10)
        old_ok = self.upid("pbsa", "verify_group", NOW - timedelta(days=3))
        # Failed more than VERIFY_FAILED_RETRY_DAYS ago: only the mismatch holds the group.
        old_failed = self.upid("pbsa", "verify_group", NOW - timedelta(days=8))
        self.snapshot(self.pbs_a, "store-a", "vm/100", ok_at, verify_state="ok", verify_upid=old_ok)
        self.snapshot(self.pbs_a, "store-a", "vm/100", failed_at, verify_state="failed", verify_upid=old_failed)
        mine = self.own_verify(NOW - timedelta(hours=2), 60)  # ended OK an hour ago, PBS skipped everything
        self.fresh[(*self.A, "", "vm/100")] = [self.answer(ok_at, "ok", old_ok),
                                               self.answer(failed_at, "failed", old_failed)]  # fmt: skip
        hold = NOW - timedelta(hours=1) + timedelta(hours=24)
        with self.assertLogs(observer.logger, "WARNING") as logs:
            obs = observer.observe_full(NOW)
        verified = {s.time: s.verified for s in obs.state.snaps[key]}
        self.assertEqual(verified, {ok_at: NOW - timedelta(days=3), failed_at: None})  # nothing new
        self.assertIn(failed_at, obs.verify_failed[key])  # the failure stays
        self.assertEqual(obs.verify_mismatch, frozenset({key}))
        self.assertEqual(obs.state.not_before[("verify", key)], hold)
        self.assertNotIn("start_verify", [a.kind for a in plan(obs.state)])
        self.assertEqual(
            [line for line in logs.output if "provenance" in line],
            ["WARNING:app.services.conductor.observer:conductor: verify provenance mismatch "
             "pbs-a.example.de/store-a/vm/100"],
        )  # fmt: skip
        self.assertNotIn(mine, [r["verify_upid"] for r in self.fresh[(*self.A, "", "vm/100")]])
        # A minute later: same hold, no new line, no new read.
        with self.assertNoLogs(observer.logger, "WARNING"):
            obs = observer.observe_full(NOW + timedelta(minutes=1))
        self.assertEqual(obs.state.not_before[("verify", key)], hold)
        # A failed hourly sync changes nothing.
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pbs_connections SET last_sync_at = %s, last_sync_ok = FALSE", (NOW,))
            conn.commit()
        obs = observer.observe_full(NOW + timedelta(minutes=2))
        self.assertEqual((obs.verify_mismatch, obs.state.not_before[("verify", key)]), (frozenset({key}), hold))
        # A restart: the hold is anchored at the task's end, the same.
        observer.reset()
        obs = observer.observe_full(NOW + timedelta(minutes=3))
        self.assertEqual((obs.verify_mismatch, obs.state.not_before[("verify", key)]), (frozenset({key}), hold))
        # After the hold the group may be verified again; it is no mismatch any more.
        obs = observer.observe_full(hold + timedelta(minutes=1))
        self.assertEqual(obs.verify_mismatch, frozenset())
        self.assertIn("start_verify", [a.kind for a in plan(obs.state)])

    # --- v3.43.7: the evidence of the double start (PBS 4.2, a group of 30 snapshots) ---

    def evidence_group(self) -> tuple:
        """30 snapshots of ct/9100: the oldest verified 40 days ago (outdated after 30), 27 verified by older
        tasks 1-27 days ago (recent), the two newest never verified. Returns (key, times, older upids)."""
        key = (*self.verify_setup()[:3], "ct/9100")
        db.set_conductor_datastore(*key[:2], verify_every_days=1)  # its turn: last verified a day ago
        times = [NOW - timedelta(days=30, hours=-i) for i in range(30)]
        older = {}
        for i, at in enumerate(times):
            if i == 0:
                older[at] = self.upid("pbsa", "verificationjob", NOW - timedelta(days=40), "store-a:v-1")
            elif i < 28:
                older[at] = self.upid("pbsa", "verificationjob", NOW - timedelta(days=1 + (i % 27)), "store-a:v-1")
            if at in older:
                self.snapshot(self.pbs_a, "store-a", "ct/9100", at, verify_state="ok", verify_upid=older[at])
            else:
                self.snapshot(self.pbs_a, "store-a", "ct/9100", at)
        return key, times, older

    def own_group_verify(self, started: datetime, minutes: int | None, ok: bool = True) -> tuple[int, str]:
        mine = self.upid("pbsa", "verify_group", started, "store-a:ct/9100")
        task_id = self.own("verify", started, minutes, ok=ok, ns="", grp="ct/9100", upid=mine)
        return task_id, mine

    def verifies_of(self, state, key) -> list:
        return [a for a in plan(state) if a.kind == "start_verify" and (a.ds, a.ns, a.group) == (key[:2], *key[2:])]

    def test_an_own_verify_that_ended_but_is_not_settled_yet_is_not_started_again(self) -> None:
        key, _times, _older = self.evidence_group()
        self.assertEqual(len(self.verifies_of(observer.observe_full(NOW - timedelta(minutes=2)).state, key)), 1)
        # Started a minute ago, ended on PBS since (no longer running), the executor settles it only AFTER
        # this tick's plan: the plan must not start the group's verify a second time.
        self.own_group_verify(NOW - timedelta(minutes=1), None)
        obs = observer.observe_full(NOW)
        self.assertEqual(self.verifies_of(obs.state, key), [])
        self.assertNotIn("start_verify", [a.kind for a in plan(obs.state)])  # one verify per datastore

    def test_after_the_settle_the_group_is_done_as_pbs_says(self) -> None:
        key, times, older = self.evidence_group()
        task_id, first = self.own_group_verify(NOW - timedelta(minutes=2), None)
        db.finish_own_task(task_id, ended_at=NOW - timedelta(minutes=1), ok=True)
        self.fresh[key] = [
            self.answer(at, "ok", first if at in (times[0], times[28], times[29]) else older[at]) for at in times
        ]
        obs = observer.observe_full(NOW)
        self.assertEqual(self.verifies_of(obs.state, key), [])
        self.assertEqual(obs.verify_mismatch, frozenset())
        self.assertNotIn(("verify", key), obs.state.not_before)

    def test_a_verify_pbs_skipped_entirely_as_recently_verified_holds_silently_and_never_alarms(self) -> None:
        """The production case: the second (double) start found every snapshot recently verified. No alarm and
        no 24 h hold; the group is held back silently for 6 h after it (no no-op verify every other tick)."""
        key, times, older = self.evidence_group()
        task_id, first = self.own_group_verify(NOW - timedelta(minutes=3), None)
        db.finish_own_task(task_id, ended_at=NOW - timedelta(minutes=2), ok=True)
        _second_id, _second = self.own_group_verify(NOW - timedelta(minutes=2), 1)
        self.fresh[key] = [
            self.answer(at, "ok", first if at in (times[0], times[28], times[29]) else older[at]) for at in times
        ]
        quiet_until = NOW - timedelta(minutes=1) + timedelta(hours=6)
        with self.assertNoLogs(observer.logger, "WARNING"):
            obs = observer.observe_full(NOW)
        self.assertEqual(obs.verify_mismatch, frozenset())
        self.assertEqual(obs.state.not_before[("verify", key)], quiet_until)
        # Also after a restart (recomputed every tick from the own task and PBS's answer).
        observer.reset()
        obs = observer.observe_full(NOW + timedelta(minutes=1))
        self.assertEqual(obs.verify_mismatch, frozenset())
        self.assertEqual(obs.state.not_before[("verify", key)], quiet_until)
        self.assertNotIn(("verify", key), observer.observe_full(NOW + timedelta(hours=6)).state.not_before)

    def test_the_silent_hold_ends_when_a_new_unverified_snapshot_is_listed(self) -> None:
        """L7: the answer of the skipped verify is read once and kept; a finished snapshot newer than that verify's
        start without a verification lifts the 6 h hold at once (the next verify does real work)."""
        key, times, older = self.evidence_group()
        task_id, first = self.own_group_verify(NOW - timedelta(minutes=3), None)
        db.finish_own_task(task_id, ended_at=NOW - timedelta(minutes=2), ok=True)
        _second_id, _second = self.own_group_verify(NOW - timedelta(minutes=2), 1)
        self.fresh[key] = [
            self.answer(at, "ok", first if at in (times[0], times[28], times[29]) else older[at]) for at in times
        ]
        self.assertIn(("verify", key), observer.observe_full(NOW).state.not_before)
        self.snapshot(self.pbs_a, "store-a", "ct/9100", NOW - timedelta(seconds=30), finished=True)  # a new backup
        observer.invalidate()  # (the next listing; the verify's answer stays as read)
        later = NOW + timedelta(minutes=1)
        state = observer.observe_full(later).state
        self.assertLessEqual(state.not_before.get(("verify", key), later), later)  # nothing holds it any more

    def test_a_newer_foreign_verify_pbs_reports_wins_over_the_stored_one(self) -> None:
        key = self.verify_setup()
        at = NOW - timedelta(days=3)
        stored = self.upid("pbsa", "verify_group", NOW - timedelta(days=2))
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, verify_state="ok", verify_upid=stored)
        self.own_verify(NOW - timedelta(hours=2), 5)
        newer = self.upid("pbsa", "verify_group", NOW - timedelta(minutes=20))  # a foreign verify on this PBS
        self.fresh[key] = [self.answer(at, "ok", newer)]
        (snap,) = observer.observe_full(NOW).state.snaps[key]
        self.assertEqual(snap.verified, NOW - timedelta(minutes=20))
        # an unparsable verification UPID keeps the stored judgement (not the snapshot's time)
        observer.reset()
        self.fresh[key] = [self.answer(at, "ok", "UPID:pbsa:garbled")]
        (snap,) = observer.observe_full(NOW + timedelta(minutes=1)).state.snaps[key]
        self.assertEqual(snap.verified, NOW - timedelta(days=2))

    def test_a_verify_that_left_a_due_snapshot_unverified_still_holds(self) -> None:
        key, times, older = self.evidence_group()
        _task_id, _mine = self.own_group_verify(NOW - timedelta(hours=2), 60)
        # PBS lists the two newest still unverified (and the outdated oldest as before): PBS should have
        # verified them (no verification at all), it did not - that is the provenance mismatch.
        self.fresh[key] = [self.answer(at, "ok", older[at]) if at in older else self.answer(at) for at in times]
        with self.assertLogs(observer.logger, "WARNING"):
            obs = observer.observe_full(NOW)
        self.assertEqual(obs.verify_mismatch, frozenset({key}))
        self.assertEqual(obs.state.not_before[("verify", key)], NOW - timedelta(hours=1) + timedelta(hours=24))

    def test_an_own_gc_that_ended_but_is_not_settled_yet_is_not_started_again(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.history(self.pbs_a, "gc", "store-a", "", NOW - timedelta(days=8), 10, True)
        self.assertIn("start_gc", [a.kind for a in plan(observer.observe_full(NOW - timedelta(minutes=5)).state)])
        gc = self.upid("pbsa", "garbage_collection", NOW - timedelta(minutes=4), "store-a")
        self.own("gc", NOW - timedelta(minutes=4), None, upid=gc)  # ended on PBS, not settled yet
        self.assertNotIn("start_gc", [a.kind for a in plan(observer.observe_full(NOW).state)])
        # its settle keeps failing: after five minutes it no longer holds the datastore (the executor's live
        # guards stand), and a restart starts that clock once more, at most five minutes
        self.assertNotIn("start_gc", [a.kind for a in plan(observer.observe_full(NOW + timedelta(minutes=5)).state)])
        self.assertIn("start_gc", [a.kind for a in plan(observer.observe_full(NOW + timedelta(minutes=6)).state)])
        observer.reset()
        self.assertNotIn("start_gc", [a.kind for a in plan(observer.observe_full(NOW + timedelta(minutes=7)).state)])
        self.assertIn("start_gc", [a.kind for a in plan(observer.observe_full(NOW + timedelta(minutes=13)).state)])

    def test_a_snapshot_that_arrived_after_the_verify_started_is_not_expected_of_it(self) -> None:
        key = self.verify_setup()
        old = NOW - timedelta(days=2)
        recent = self.upid("pbsa", "verify_group", NOW - timedelta(days=1))
        self.snapshot(self.pbs_a, "store-a", "vm/100", old, verify_state="ok", verify_upid=recent)
        late = NOW - timedelta(minutes=20)
        self.snapshot(self.pbs_a, "store-a", "vm/100", late)
        self.own_verify(NOW - timedelta(minutes=30), 5)
        self.fresh[key] = [self.answer(old, "ok", recent), self.answer(late)]
        obs = observer.observe_full(NOW)
        self.assertEqual(obs.verify_mismatch, frozenset())
        self.assertNotIn(("verify", key), obs.state.not_before)

    def test_a_named_snapshot_verify_changes_only_that_snapshot(self) -> None:
        key = self.verify_setup()
        first, second = NOW - timedelta(days=3), NOW - timedelta(days=2)
        foreign = self.upid("pbsa", "verify_snapshot", NOW - timedelta(days=1))
        self.snapshot(self.pbs_a, "store-a", "vm/100", first, verify_state="ok", verify_upid=foreign)
        self.snapshot(self.pbs_a, "store-a", "vm/100", second)
        before = observer.observe_full(NOW - timedelta(minutes=40)).state.snaps[key]  # before the verify
        mine = self.own_verify(NOW - timedelta(minutes=30), 5, snapshot_time=second)
        self.fresh[(*self.A, "", "vm/100")] = [self.answer(first, "ok", foreign), self.answer(second, "ok", mine)]
        after = observer.observe_full(NOW).state.snaps[key]
        self.assertEqual(after[0], before[0])
        self.assertEqual((before[1].verified, after[1].verified), (None, NOW - timedelta(minutes=25)))

    def test_the_group_is_read_once_and_an_unreadable_read_invents_nothing(self) -> None:
        key = self.verify_setup()
        at = NOW - timedelta(days=2)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at)
        self.snapshot(self.pbs_a, "store-a", "ct/101", at)
        mine = self.own_verify(NOW - timedelta(minutes=30), 20)
        self.fresh[(*self.A, "", "vm/100")] = [self.answer(at, "ok", mine)]
        failing = self.upid("pbsa", "verify_group", NOW - timedelta(minutes=30), "store-a:/ct/101")
        self.own("verify", NOW - timedelta(minutes=30), 20, ns="", grp="ct/101", upid=failing)
        self.fresh[(*self.A, "", "ct/101")] = observer.APIError("timeout")
        observer.observe_full(NOW)
        reads = [c for c in self.calls if c.startswith("snapshots:")]
        # vm/100 answered at once; ct/101 failed through both registrations of the PBS.
        self.assertEqual(reads, ["snapshots:store-a::vm/100", "snapshots:store-a::ct/101", "snapshots:store-a::ct/101"])
        obs = observer.observe_full(NOW + timedelta(minutes=1))
        self.assertEqual([c for c in self.calls if c.startswith("snapshots:")], reads)  # memo and back-off
        self.assertEqual(obs.state.snaps[key][0].verified, NOW - timedelta(minutes=10))
        self.assertIsNone(obs.state.snaps[(*self.A, "", "ct/101")][0].verified)  # stored state stands
        self.assertTrue(self.datastore_of(obs.state).known)  # the PBS is not blind
        self.assertNotIn(("pbs", "pbs-a.example.de"), observer.unreadable())
        # Once the stored listing shows our verification, PBS is not asked any more.
        self.snapshot(self.pbs_a, "store-a", "vm/100", at - timedelta(days=1), verify_state="ok", verify_upid=mine)
        observer.invalidate()
        self.calls.clear()
        observer.observe_full(NOW + timedelta(minutes=10))
        self.assertNotIn("snapshots:store-a::vm/100", self.calls)

    def test_a_failing_maintenance_read_keeps_the_running_tasks(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.running["pbs-a.example.de"] = [self.task("gc", "store-a")]
        self.maintenance["pbs-a.example.de"] = RuntimeError("unexpected answer")
        state = observer.observe(NOW)
        self.assertEqual([(t.kind, t.ds) for t in state.tasks], [("gc", self.A)])  # still occupies
        self.assertFalse(self.datastore_of(state).known)
        self.assertIn("configuration unreadable", observer.unreadable()[("datastore", *self.A)])
        self.calls.clear()
        observer.observe(NOW + timedelta(minutes=1))
        self.assertNotIn(f"maintenance:{self.pbs_a}", self.calls)  # backed off, no timeout every tick

    def test_a_failed_own_gc_sets_a_gc_backoff(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.own("gc", NOW - timedelta(hours=1), 30, ok=False, upid=self.upid("pbsa", "garbage_collection", NOW, "x"))
        state = observer.observe(NOW)
        self.assertEqual(state.not_before[("gc", (*self.A, "", ""))], NOW - timedelta(minutes=30) + timedelta(hours=1))

    def test_switches_reach_the_state(self) -> None:
        db.set_switch("global", "", "pause", NOW + timedelta(hours=1), "tester")
        db.set_switch("pbs", "pbs-a.example.de", "maintenance", NOW + timedelta(hours=2), "tester")
        db.set_switch("pbs", "pbs-b.example.de", "maintenance", NOW - timedelta(minutes=1), "tester")  # expired
        db.set_switch("pbs", "pbs-c.example.de", "maintenance", None, "tester")  # until "continue"
        state = observer.observe(NOW)
        self.assertEqual((state.global_pause_until, state.global_stopped), (NOW + timedelta(hours=1), False))
        self.assertEqual(set(state.pbs_maintenance), {"pbs-a.example.de", "pbs-c.example.de"})
        self.assertEqual(state.pbs_maintenance["pbs-a.example.de"], NOW + timedelta(hours=2))
        self.assertGreater(state.pbs_maintenance["pbs-c.example.de"], NOW + timedelta(days=3650))
        db.set_switch("global", "", "stop", None, "tester")
        state = observer.observe(NOW)
        self.assertEqual((state.global_pause_until, state.global_stopped), (None, True))
        db.set_switch("global", "", "pause", NOW - timedelta(seconds=1), "tester")  # expired: not set
        state = observer.observe(NOW)
        self.assertEqual((state.global_pause_until, state.global_stopped), (None, False))

    def test_a_datastore_in_maintenance_mode_is_not_known(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.maintenance["pbs-a.example.de"] = {"store-a": "offline,message=disk swap"}
        with self.assertLogs(observer.logger, "INFO") as logs:
            state = observer.observe(NOW)
        self.assertFalse(self.datastore_of(state).known)
        self.assertIn("offline", observer.unreadable()[("datastore", *self.A)])
        self.assertEqual(len([line for line in logs.output if "maintenance mode" in line]), 1)
        self.assertNotIn(f"gc_status:{self.pbs_a}:store-a", self.calls)  # an offline store answers no data call
        self.assertNotIn("start_gc", [a.kind for a in plan(state)])
        self.maintenance.clear()
        self.assertTrue(self.datastore_of(observer.observe(NOW + timedelta(minutes=1))).known)
        self.assertNotIn(("datastore", *self.A), observer.unreadable())

    def test_groups_in_nested_namespaces_below_a_route_destination_are_offsite_groups(self) -> None:
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": "pbs-a.example.de", "fingerprint": "", "datastore": "store-a",
              "namespace": "sub", "pbs_id": self.pbs_a}],
        )  # fmt: skip
        rid = db.upsert_conductor_route(
            src_host="pbs-a.example.de", src_store="store-a", src_ns="", dst_host="pbs-b.example.de",
            dst_store="store-b", dst_ns="off/site",
        )  # fmt: skip
        db.set_conductor_cluster(self.cid, default_offsite_route=rid)
        offsite = ("pbs-b.example.de", "store-b", "off/site/sub", "vm/100")
        self.history(self.pbs_b, "sync", "store-b", "", NOW - timedelta(hours=5), 30, True, ns="off/site")
        self.history(self.pbs_b, "sync", "store-b", "", NOW - timedelta(hours=2), 30, False, ns="off/site")
        self.history(self.pbs_b, "sync", "store-b", "", NOW - timedelta(hours=1), 30, True, ns="off/other")
        state = observer.observe(NOW)
        self.assertEqual(self.guest(state, 100).offsite, offsite)
        self.assertEqual(state.last_sync[offsite], NOW - timedelta(hours=5) + timedelta(minutes=30))
        self.assertEqual(state.not_before[("sync", offsite)], NOW - timedelta(hours=2) + timedelta(minutes=30, hours=1))

    # --- stage 2, task 4: what the planner's actions need ---

    B = ("pbs-b.example.de", "store-b")

    def own_b(self, started: datetime, minutes: int, node: str = "pbsb", ok: bool = True) -> str:
        """A finished own verify of vm/100's copy on pbs-b; returns its UPID."""
        mine = self.upid(node, "verify_group", started, "store-b:/vm/100")
        db.record_own_task(pbs_host=self.B[0], store=self.B[1], kind="verify", grp="vm/100", upid=mine,
                           started_at=started, ended_at=started + timedelta(minutes=minutes), ok=ok)  # fmt: skip
        return mine

    def test_pull_namespaces_reach_the_datastores(self) -> None:
        self.offsite_setup()
        self.snapshot(self.pbs_b, "store-b", "vm/100", NOW - timedelta(days=1), ns="sub/deep")
        state = observer.observe(NOW)
        by_key = {d.key: d.pull_namespaces for d in state.datastores}
        self.assertEqual(by_key[self.B], frozenset({"", "sub/deep"}))  # the route's target and below it
        self.assertEqual(by_key[self.A], frozenset())

    def test_pull_namespaces_one_definition(self) -> None:
        roots = {("h", "s", "off")}
        found = {("h", "s", "off/berlin"), ("h", "s", "offline"), ("h", "s", "off/direct"), ("x", "s", "off/a")}
        self.assertEqual(
            observer.pull_namespaces(roots, found, {("h", "s", "off/direct")}),
            {("h", "s", "off"), ("h", "s", "off/berlin")},
        )

    def test_retention_per_group_through_the_settings_chain(self) -> None:
        db.set_conductor_cluster(self.cid, night_end="13:30")  # stage 3: NOW (13:00 local) inside the night window
        offsite, primary = self.offsite_setup()
        at = NOW - timedelta(days=1)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at)
        self.snapshot(self.pbs_a, "store-a", "vm/555", at)  # no guest Backup Sentinel knows
        self.snapshot(self.pbs_b, "store-b", "vm/100", at)
        self.snapshot(self.pbs_b, "store-b", "vm/777", at)  # someone else's copy in the pull namespace
        unknown, foreign_copy = (*self.A, "", "vm/555"), (*self.B, "", "vm/777")
        state = observer.observe(NOW)
        self.assertEqual(state.retention[primary], chain.DAILY_DEFAULT)
        self.assertEqual(state.retention[unknown], chain.DAILY_DEFAULT)
        self.assertEqual(state.retention[offsite], chain.OFFSITE_DEFAULT)
        self.assertEqual(state.retention[foreign_copy], chain.OFFSITE_DEFAULT)
        self.assertEqual(state.retention[(*self.A, "", "ct/101")], chain.DAILY_DEFAULT)  # a guest without snapshots yet
        # The namespace's own rows, the guest's cadence and its override.
        db.set_conductor_namespace(*self.A, "", {"keep-daily": 9}, {"keep-weekly": 3})
        db.set_conductor_namespace(*self.B, "", {"keep-last": 2}, None)
        vm_id = next(g["id"] for g in db.list_cluster_guests(self.cid) if g["vmid"] == 100)
        db.upsert_guest_conductor(vm_id, c_cadence="weekly")
        state = observer.observe(NOW)
        self.assertEqual(
            (state.retention[primary], state.retention[unknown], state.retention[offsite]),
            ({"keep-weekly": 3}, {"keep-daily": 9}, {"keep-last": 2}),
        )
        db.upsert_guest_conductor(vm_id, c_retention={"keep-last": 12})
        state = observer.observe(NOW)
        self.assertEqual((state.retention[primary], state.retention[offsite]), ({"keep-last": 12}, {"keep-last": 2}))
        prunes = {(a.ds, a.group): a.keep for a in plan(state) if a.kind == "prune"}
        # vm/100 is being written or verified; the verifies wait for the night's backups, so vm/555 is pruned too
        self.assertEqual(prunes, {(self.A, "vm/555"): {"keep-daily": 9}, (self.B, "vm/777"): {"keep-last": 2}})

    def test_a_failed_verification_reaches_the_planner_and_waits_seven_days(self) -> None:
        key = self.verify_setup()
        at = NOW - timedelta(days=3)
        failed_at = NOW - timedelta(days=2)
        failed = self.upid("pbsa", "verify_group", failed_at)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at, verify_state="failed", verify_upid=failed)
        obs = observer.observe_full(NOW)
        (snap,) = obs.state.snaps[key]
        self.assertEqual((snap.verified, snap.verify_failed_at), (None, failed_at))
        self.assertNotIn(("verify", key), obs.state.not_before)  # one mechanism: the planner's open set
        self.assertNotIn("start_verify", [a.kind for a in plan(obs.state)])
        until = failed_at + timedelta(days=7)
        (action,) = [a for a in plan(observer.observe(until)) if a.kind == "start_verify"]
        self.assertEqual((action.group, action.snapshots, action.ignore_verified), ("vm/100", (at,), False))

    # --- retention: fail closed ---

    def lenient(self, vmid: int = 100, keep: dict | None = None) -> None:
        vm_id = next(g["id"] for g in db.list_cluster_guests(self.cid) if g["vmid"] == vmid)
        db.upsert_guest_conductor(vm_id, c_retention=keep or {"keep-last": 50})

    def test_an_off_clusters_guest_keeps_its_override(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))
        self.lenient()
        state = observer.observe(NOW)
        self.assertEqual(state.guests, ())  # nothing is planned for the cluster ...
        self.assertEqual(state.retention[(*self.A, "", "vm/100")], {"keep-last": 50})  # ... its retention counts

    def test_a_cluster_whose_plans_cannot_be_read_leaves_its_datastores_unpruned(self) -> None:
        offsite, primary = self.offsite_setup()
        db.set_conductor_datastore("pbs-b.example.de", "store-c", mode="dry_run")
        at = NOW - timedelta(days=1)
        for pbs_id, store, group in ((self.pbs_a, "store-a", "vm/100"), (self.pbs_b, "store-b", "vm/100"),
                                     (self.pbs_b, "store-c", "vm/900")):  # fmt: skip
            self.snapshot(pbs_id, store, group, at)
        real = observer.page.load_plans

        def failing(cid, *args, **kwargs):
            if cid == self.cid:
                raise RuntimeError("policy table unreadable")
            return real(cid, *args, **kwargs)

        with mock.patch.object(observer.page, "load_plans", side_effect=failing):
            state = observer.observe(NOW)
        self.assertNotIn(primary, state.retention)  # what the cluster's guests target
        self.assertNotIn(offsite, state.retention)  # and what a route copies them into
        self.assertEqual(state.retention[("pbs-b.example.de", "store-c", "", "vm/900")], chain.DAILY_DEFAULT)
        self.assertNotIn("prune", [a.kind for a in plan(state) if a.ds in (self.A, self.B)])
        with mock.patch.object(observer.page, "load_plans", side_effect=failing), mock.patch.object(
            observer, "_cluster_stores", side_effect=RuntimeError("no targets either")
        ):  # fmt: skip
            self.assertEqual(observer.observe(NOW).retention, {})  # which datastores? none is pruned

    def test_a_failing_pve_observation_does_not_change_the_retention(self) -> None:
        _, primary = self.offsite_setup()
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))
        self.lenient()
        with mock.patch.object(observer, "_read_cluster", side_effect=RuntimeError("PVE says no")):
            state = observer.observe(NOW)
        self.assertEqual(state.guests, ())
        self.assertEqual(state.retention[primary], {"keep-last": 50})

    def test_below_a_pull_root_provenance_says_pull_and_retention_follows_the_root(self) -> None:
        # Task 9 fix round 1 (C1b): every group of a sub-namespace that follows a pull root is pruned by the
        # root's offsite retention, as the takeover preview says ("Offsite-Kopien: folgt <root>").
        self.offsite_setup()
        db.upsert_conductor_route(src_host="pbs-a.example.de", src_store="store-a", src_ns="",
                                  dst_host="pbs-b.example.de", dst_store="store-c", dst_ns="off")  # fmt: skip
        db.set_conductor_datastore("pbs-b.example.de", "store-c", mode="dry_run")
        self.snapshot(self.pbs_b, "store-c", "vm/900", NOW - timedelta(days=1), ns="off/old")  # a guest moved away
        state = observer.observe(NOW)
        store_c = next(d for d in state.datastores if d.key == ("pbs-b.example.de", "store-c"))
        self.assertIn("off/old", store_c.pull_namespaces)
        self.assertEqual(state.retention[("pbs-b.example.de", "store-c", "off/old", "vm/900")], chain.OFFSITE_DEFAULT)

    def test_an_offsite_copy_below_the_route_target_uses_the_route_targets_row(self) -> None:
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": "pbs-a.example.de", "fingerprint": "", "datastore": "store-a",
              "namespace": "prod", "pbs_id": self.pbs_a}],
        )  # fmt: skip
        rid = db.upsert_conductor_route(src_host="pbs-a.example.de", src_store="store-a", src_ns="",
                                        dst_host="pbs-b.example.de", dst_store="store-b", dst_ns="off")  # fmt: skip
        db.set_conductor_cluster(self.cid, default_offsite_route=rid)
        db.set_conductor_namespace("pbs-b.example.de", "store-b", "off", {"keep-last": 8}, None)
        state = observer.observe(NOW)
        copy = ("pbs-b.example.de", "store-b", "off/prod", "vm/100")
        self.assertEqual(self.guest(state, 100).offsite, copy)
        self.assertEqual(state.retention[copy], {"keep-last": 8})

    def test_an_invalid_retention_gives_none(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))
        self.snapshot(self.pbs_a, "store-a", "vm/555", NOW - timedelta(days=1))
        db.set_conductor_namespace(*self.A, "", {"keep-last": 0}, None)  # stored before validation, say
        self.lenient(keep={"keep-forever": 3})
        state = observer.observe(NOW)
        self.assertNotIn((*self.A, "", "vm/100"), state.retention)
        self.assertNotIn((*self.A, "", "vm/555"), state.retention)

    def test_one_missed_answer_of_a_pbs_is_asked_again_before_it_counts_as_unknown(self) -> None:
        conn = {"id": 1, "name": "pbs-a"}
        observer._health.reset()
        self.addCleanup(observer._health.reset)
        answers = [observer.APIError("PBS API request timed out"), [{"upid": "U"}]]

        def running(_conn):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(observer._health, "rights", return_value=True), \
                mock.patch.object(observer, "fetch_running_tasks", side_effect=running):  # fmt: skip
            self.assertEqual(observer._read_pbs("pbs-x.example.de", [conn]), [{"upid": "U"}])
            self.assertEqual(observer._health.down_now(), {})
            answers[:] = [observer.APIError("timed out"), observer.APIError("timed out again")]
            self.assertIsNone(observer._read_pbs("pbs-x.example.de", [conn]))
        self.assertEqual(observer._health.down_now(), {("pbs", "pbs-x.example.de"): "pbs-a: timed out again"})
        self.assertEqual(answers, [])  # asked twice, not more

    def test_two_guests_claiming_one_group_prune_it_by_the_stricter_value(self) -> None:
        key = ("h", "s", "", "vm/1")
        mine = observer._RetentionGuest(key, None, {"keep-daily": 30, "keep-monthly": 6}, "daily", 1, 1)
        other = observer._RetentionGuest(key, None, {"keep-daily": 14, "keep-monthly": 12}, "daily", 2, 1)

        def resolved(*guests):
            return observer._retention({key}, list(guests), set(), {}, {}, {}).get(key)

        self.assertEqual(resolved(mine), {"keep-daily": 30, "keep-monthly": 6})
        self.assertEqual(resolved(mine, other), {"keep-daily": 14, "keep-monthly": 6})
        # an option only one rule has keeps nothing by the other rule: dropped
        only_daily = observer._RetentionGuest(key, None, {"keep-daily": 20}, "daily", 3, 1)
        self.assertEqual(resolved(mine, only_daily), {"keep-daily": 20})
        # no option in common: the rule that keeps less, whole
        last = observer._RetentionGuest(key, None, {"keep-last": 3}, "daily", 4, 1)
        self.assertEqual(resolved(mine, last), {"keep-last": 3})
        # the default of the chain is a rule like any other
        plain = observer._RetentionGuest(key, None, None, "daily", 5, 1)
        self.assertEqual(resolved(plain, mine), {"keep-daily": 30, "keep-monthly": 6})
        # a claim that cannot be resolved still gives none (fail closed)
        broken = observer._RetentionGuest(key, None, {"keep-forever": 1}, "daily", 6, 1)
        self.assertIsNone(resolved(mine, broken))

    def test_shared_groups_names_the_guests_of_a_doubled_group(self) -> None:
        key, copy = ("h", "s", "", "vm/1"), ("o", "s", "", "vm/1")
        a = observer._RetentionGuest(key, copy, None, "daily", 1, 1)
        b = observer._RetentionGuest(key, None, None, "daily", 2, 1)
        c = observer._RetentionGuest(("h", "s", "", "vm/2"), None, None, "daily", 1, 2)
        self.assertEqual(observer.shared_groups([a, b, c]), {key: [a, b]})

    def test_a_guests_own_offsite_retention_prunes_its_copy_only(self) -> None:
        offsite, primary = self.offsite_setup()
        rid = db.list_conductor_routes()[0]["id"]
        db.set_conductor_cluster(self.cid, default_offsite_route=rid)
        db.set_conductor_namespace(*self.B, "", {"keep-last": 8}, None)
        self.policy(c_retention_offsite={"keep-last": 2, "keep-monthly": 3})
        state = observer.observe(NOW)
        self.assertEqual(state.retention[offsite], {"keep-last": 2, "keep-monthly": 3})
        self.assertEqual(state.retention[primary], chain.DAILY_DEFAULT)  # the backup target: untouched
        # "do not prune" on the copy's namespace beats the guest's own offsite retention
        db.set_conductor_namespace(*self.B, "", {"keep-last": 8}, None, no_prune=True)
        self.assertNotIn(offsite, observer.observe(NOW).retention)

    def policy(self, vmid: int = 100, **fields) -> None:
        vm_id = next(g["id"] for g in db.list_cluster_guests(self.cid) if g["vmid"] == vmid)
        db.upsert_guest_conductor(vm_id, **fields)

    def test_a_known_guest_without_a_target_leaves_its_group_unpruned(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        at = NOW - timedelta(days=1)
        for group in ("vm/100", "ct/101", "vm/555"):
            self.snapshot(self.pbs_a, "store-a", group, at)
        self.policy(c_backup="storage", c_storage="gone", c_retention={"keep-last": 50})  # unknown_storage
        state = observer.observe(NOW)
        self.assertNotIn((*self.A, "", "vm/100"), state.retention)  # not the daily default: its override is unknown
        self.assertEqual(state.retention[(*self.A, "", "ct/101")], chain.DAILY_DEFAULT)
        self.assertEqual(state.retention[(*self.A, "", "vm/555")], chain.DAILY_DEFAULT)

    def test_a_guest_set_to_no_backup_keeps_its_old_group_unpruned(self) -> None:
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=40))
        self.policy(c_backup="none")
        self.assertNotIn((*self.A, "", "vm/100"), observer.observe(NOW).retention)

    def test_an_unplaceable_guest_does_not_touch_another_clusters_guest_of_the_same_vmid(self) -> None:
        db.sync_cluster_inventory(
            self.other, [{"name": "pve9", "status": "online"}],
            [{"node_name": "pve9", "vmid": 100, "name": "other100", "backup_kind": "daily", "last_backup_at": None}],
        )  # fmt: skip
        db.replace_pve_pbs_targets(
            self.other,
            [{"storage_id": "pbs-c", "server": "pbs-b.example.de", "fingerprint": "", "datastore": "store-c",
              "namespace": "", "pbs_id": self.pbs_b}],
        )  # fmt: skip
        db.set_conductor_cluster(self.other, default_storage="pbs-c")
        db.set_conductor_datastore(*self.A, mode="dry_run")
        db.set_conductor_datastore("pbs-b.example.de", "store-c", mode="dry_run")
        at = NOW - timedelta(days=1)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at)
        self.snapshot(self.pbs_b, "store-c", "vm/100", at)
        self.policy(c_backup="none")
        state = observer.observe(NOW)
        self.assertNotIn((*self.A, "", "vm/100"), state.retention)
        self.assertEqual(state.retention[("pbs-b.example.de", "store-c", "", "vm/100")], chain.DAILY_DEFAULT)

    def test_the_override_applies_to_the_primary_only_the_copy_follows_the_route_target(self) -> None:
        offsite, primary = self.offsite_setup()
        rid = db.list_conductor_routes()[0]["id"]
        db.set_conductor_cluster(self.cid, default_offsite_route=rid)
        db.set_conductor_namespace(*self.B, "", {"keep-last": 8}, None)
        state = observer.observe(NOW)
        self.assertEqual(state.retention[offsite], {"keep-last": 8})  # no override: the route target's row
        self.lenient()
        state = observer.observe(NOW)
        self.assertEqual(state.retention[primary], {"keep-last": 50})  # the override: the primary backup only
        self.assertEqual(state.retention[offsite], {"keep-last": 8})  # the copy: still the route target's row

    def test_an_unplaceable_guest_blocks_the_same_group_of_another_cluster_on_a_shared_store(self) -> None:
        db.sync_cluster_inventory(
            self.other, [{"name": "pve9", "status": "online"}],
            [{"node_name": "pve9", "vmid": 100, "name": "other100", "backup_kind": "daily", "last_backup_at": None}],
        )  # fmt: skip
        db.replace_pve_pbs_targets(
            self.other,
            [{"storage_id": "pbs-a", "server": "pbs-a.example.de", "fingerprint": "", "datastore": "store-a",
              "namespace": "", "pbs_id": self.pbs_a_again}],
        )  # fmt: skip
        db.set_conductor_cluster(self.other, default_storage="pbs-a")
        db.set_conductor_datastore(*self.A, mode="dry_run")
        self.snapshot(self.pbs_a, "store-a", "vm/100", NOW - timedelta(days=1))
        self.policy(c_backup="none")  # cluster pve-berlin's vm/100 cannot be placed
        # Intended (fail closed): whose group it is cannot be told, so neither cluster's claim prunes it.
        self.assertNotIn((*self.A, "", "vm/100"), observer.observe(NOW).retention)

    def test_a_gateway_error_counts_as_transport(self) -> None:
        import urllib.error

        for code, transport in ((502, True), (503, True), (504, True), (500, False), (404, False)):
            exc = observer.APIError(f"PBS API returned HTTP {code}")
            exc.__cause__ = urllib.error.HTTPError("https://pbs", code, "x", {}, None)
            self.assertEqual(observer._transport_error(exc), transport, code)

    def test_a_permanently_failing_task_does_not_keep_the_hosts_other_tasks_unread(self) -> None:
        key = self.verify_setup()
        at = NOW - timedelta(days=2)
        started = NOW - timedelta(minutes=30)
        upids = {}
        for group in ("vm/100", "ct/101"):
            self.snapshot(self.pbs_a, "store-a", group, at)
            upids[group] = self.upid("pbsa", "verify_group", started, f"store-a:/{group}")
            self.own("verify", started, 20, ns="", grp=group, upid=upids[group])
        self.fresh[(*self.A, "", "vm/100")] = observer.APIError("PBS API returned HTTP 404: no such group")
        self.fresh[(*self.A, "", "ct/101")] = [self.answer(at, "ok", upids["ct/101"])]
        with self.assertLogs(observer.logger, "WARNING") as logs:
            obs = observer.observe_full(NOW)
        self.assertIn("snapshots:store-a::ct/101", self.calls)  # read in the same tick
        self.assertEqual(obs.state.snaps[(*self.A, "", "ct/101")][0].verified, NOW - timedelta(minutes=10))
        self.assertIsNone(obs.state.snaps[key][0].verified)
        self.assertEqual(len([line for line in logs.output if "unreadable" in line]), 1)
        self.calls.clear()
        with self.assertNoLogs(observer.logger, "WARNING"):
            observer.observe_full(NOW + timedelta(minutes=1))
        self.assertEqual([c for c in self.calls if c.startswith("snapshots:")], [])  # the task backs off

    def test_a_transport_error_backs_the_host_off(self) -> None:
        import urllib.error

        self.verify_setup()
        at = NOW - timedelta(days=2)
        refused = observer.APIError("PBS API request failed: connection refused")
        refused.__cause__ = urllib.error.URLError("connection refused")
        for group, answer in (("vm/100", refused), ("ct/101", [])):
            self.snapshot(self.pbs_a, "store-a", group, at)
            upid = self.upid("pbsa", "verify_group", NOW - timedelta(minutes=30), f"store-a:/{group}")
            self.own("verify", NOW - timedelta(minutes=30), 20, ns="", grp=group, upid=upid)
            self.fresh[(*self.A, "", group)] = answer
        observer.observe_full(NOW)
        self.assertEqual([c for c in self.calls if c.startswith("snapshots:")], ["snapshots:store-a::vm/100"] * 2)

    def test_an_unreadable_answer_leaves_the_stored_state_and_backs_off(self) -> None:
        key = self.verify_setup()
        at = NOW - timedelta(days=2)
        self.snapshot(self.pbs_a, "store-a", "vm/100", at)
        self.own_verify(NOW - timedelta(minutes=30), 20)
        self.fresh[(*self.A, "", "vm/100")] = ValueError("Expecting value: line 1 column 1 (char 0)")
        obs = observer.observe_full(NOW)  # the tick goes on
        self.assertIsNone(obs.state.snaps[key][0].verified)
        self.assertTrue(self.datastore_of(obs.state).known)
        reads = [c for c in self.calls if c.startswith("snapshots:")]
        self.assertEqual(len(reads), 2)  # both registrations of the PBS
        observer.observe_full(NOW + timedelta(minutes=1))
        self.assertEqual([c for c in self.calls if c.startswith("snapshots:")], reads)  # backed off

    def test_the_read_back_off_is_per_pbs_host(self) -> None:
        self.verify_setup()
        at = NOW - timedelta(days=2)
        for group in ("vm/100", "ct/101"):
            self.snapshot(self.pbs_a, "store-a", group, at)
            started = NOW - timedelta(minutes=30)
            upid = self.upid("pbsa", "verify_group", started, f"store-a:/{group}")
            self.own("verify", started, 20, ns="", grp=group, upid=upid)
            self.fresh[(*self.A, "", group)] = TimeoutError("timed out")
        observer.observe_full(NOW)
        # The first group timed out through both registrations; the second was not asked.
        self.assertEqual([c for c in self.calls if c.startswith("snapshots:")], ["snapshots:store-a::vm/100"] * 2)
        self.calls.clear()
        observer.observe_full(NOW + timedelta(minutes=4))
        self.assertEqual([c for c in self.calls if c.startswith("snapshots:")], [])
        with mock.patch.object(observer._time, "monotonic", return_value=observer._time.monotonic() + 301):
            observer.observe_full(NOW + timedelta(minutes=6))
        self.assertEqual([c for c in self.calls if c.startswith("snapshots:")], ["snapshots:store-a::vm/100"] * 2)

    def test_a_foreign_node_verify_on_a_pull_target_is_not_verified_here(self) -> None:
        offsite, _ = self.offsite_setup()
        at = NOW - timedelta(days=2)
        self.snapshot(self.pbs_b, "store-b", "vm/100", at)
        self.own_b(NOW - timedelta(minutes=30), 20)
        source = self.upid("pbsa", "verify_group", NOW - timedelta(days=1), "store-a:/vm/100")
        self.fresh[(*self.B, "", "vm/100")] = [self.answer(at, "ok", source)]  # the pulled manifest's mark
        (snap,) = observer.observe_full(NOW).state.snaps[offsite]
        self.assertIsNone(snap.verified)

    def test_same_node_name_on_both_ends_the_stored_judgement_stands(self) -> None:
        self.node_names = {self.pbs_a: "pbs", self.pbs_b: "pbs"}
        offsite, _ = self.offsite_setup()
        unverified_at, verified_at = NOW - timedelta(days=3), NOW - timedelta(days=2)
        self.snapshot(self.pbs_b, "store-b", "vm/100", unverified_at)
        self.snapshot(self.pbs_b, "store-b", "vm/100", verified_at, verify_state="ok",
                      verify_upid=self.upid("pbs", "verify_group", verified_at + timedelta(hours=4)))  # fmt: skip
        self.history(self.pbs_b, "verify", "store-b", "vm/100", verified_at + timedelta(hours=4), 15, True)
        stored = {s.time: s.verified for s in observer.observe_full(NOW).state.snaps[offsite]}
        self.assertEqual(stored, {unverified_at: None, verified_at: verified_at + timedelta(hours=4, minutes=15)})
        self.own_b(NOW - timedelta(minutes=30), 20, node="pbs")
        other = self.upid("pbs", "verify_group", NOW - timedelta(days=1), "store-a:/vm/100")  # where? cannot tell
        self.fresh[(*self.B, "", "vm/100")] = [self.answer(unverified_at, "ok", other),
                                               self.answer(verified_at, "ok", other)]  # fmt: skip
        after = {s.time: s.verified for s in observer.observe_full(NOW).state.snaps[offsite]}
        self.assertEqual(after, stored)

    def test_a_snapshot_pulled_in_before_the_verifys_start_but_reported_unverified_stays_unverified(self) -> None:
        offsite, _ = self.offsite_setup()
        verified_one, pulled = NOW - timedelta(days=3), NOW - timedelta(days=2)  # both older than the verify
        self.snapshot(self.pbs_b, "store-b", "vm/100", verified_one)
        self.snapshot(self.pbs_b, "store-b", "vm/100", pulled)
        mine = self.own_b(NOW - timedelta(minutes=30), 20)
        self.fresh[(*self.B, "", "vm/100")] = [self.answer(verified_one, "ok", mine), self.answer(pulled)]
        obs = observer.observe_full(NOW)
        verified = {s.time: s.verified for s in obs.state.snaps[offsite]}
        self.assertEqual(verified, {verified_one: NOW - timedelta(minutes=10), pulled: None})
        self.assertEqual(obs.verify_mismatch, frozenset())


class PullTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_route RESTART IDENTITY CASCADE")
            conn.commit()

    def test_pull_targets_from_routes_and_pull_jobs(self) -> None:
        from app.services.conductor import proposal_store

        routes = [{"dst_host": "pbs-b", "dst_store": "store-b", "dst_ns": "berlin"}]
        jobs = [
            {"pbs_id": 1, "direction": "pull", "store": "store-c", "ns": ""},
            {"pbs_id": 1, "direction": "push", "store": "store-d", "ns": ""},
            {"pbs_id": 9, "direction": "pull", "store": "store-e", "ns": ""},
        ]
        self.assertEqual(
            proposal_store.pull_targets(routes, jobs, {1: "pbs-a"}),
            {("pbs-b", "store-b", "berlin"), ("pbs-a", "store-c", "")},
        )
