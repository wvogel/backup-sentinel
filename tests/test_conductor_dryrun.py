"""The conductor's dry run: virtual tasks over the observed state, decisions
recorded once, never a write to PVE or PBS."""

import asyncio
import json
import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from unittest import mock

from app.services.conductor import dryrun
from app.services.conductor.model import Cluster, Datastore, Guest, Node, Snap, State, Task
from app.services.conductor.settings import GuestPlan

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
DAY_START = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)
DS = ("pbs-a.example.de", "store-a")
PLAN = GuestPlan(True, "pbs-a", "daily", None, "", None, None)


def guest(vmid: int, node: str = "pve1", cid: int = 1, **kw) -> Guest:
    fields = {
        "cluster_id": cid,
        "vmid": vmid,
        "group": f"vm/{vmid}",
        "node": node,
        "plan": PLAN,
        "target": (*DS, "", f"vm/{vmid}"),
        "offsite": None,
        "route_id": None,
        "est_incremental_s": 600,
        "est_full_s": 3000,
        "bitmap_intact": True,
        "attempts": 0,
        "needs_attention": False,
    } | kw
    return Guest(**fields)


def make_state(now: datetime, cid: int = 1, guests=None, *, slow=False, ds_mode="off", snaps=None, **kw) -> State:
    guests = [guest(100, cid=cid)] if guests is None else guests
    return State(
        now=now,
        clusters=(Cluster(cid, "dry_run", DAY_START, DAY_START - timedelta(days=1), None, False),),
        nodes=(Node(cid, "pve1", True, None), Node(cid, "pve2", True, None)),
        guests=tuple(guests),
        datastores=(Datastore(DS, ds_mode, slow, 7, 30, kw.pop("last_gc_end", now), True),),
        snaps=snaps or {},
        **kw,
    )


def row(i: int, kind: str, start: datetime, end: datetime, **kw) -> dict:
    return {
        "id": i,
        "decided_at": start,
        "cluster_id": 1,
        "pbs_host": DS[0],
        "store": DS[1],
        "ns": "",
        "grp": "vm/100",
        "node": "pve1",
        "kind": kind,
        "reason": "",
        "virtual_start": start,
        "virtual_end": end,
        "mode": "dry_run",
        "upid": "",
        "route_id": None,
        "aborted_at": None,
        "ended": end <= NOW,
        "src_host": "",
        "src_store": "",
    } | kw


class OverlayTests(unittest.TestCase):
    """The virtual state on top of the observed one (pure)."""

    KEY = (*DS, "", "vm/100")

    def test_running_virtual_task_is_ours(self) -> None:
        state = dryrun.overlay(
            make_state(NOW), [row(7, "start_backup", NOW - timedelta(minutes=5), NOW + timedelta(minutes=5))]
        )
        (task,) = state.tasks
        self.assertEqual(
            (task.kind, task.ours, task.upid, task.node, task.cluster_id), ("backup", True, "virtual:7", "pve1", 1)
        )

    def test_finished_virtual_backup_is_a_virtual_snapshot(self) -> None:
        real = Snap(NOW - timedelta(days=1), None, None, True)
        start, end = NOW - timedelta(hours=2), NOW - timedelta(hours=1)
        state = dryrun.overlay(make_state(NOW, snaps={self.KEY: (real,)}), [row(1, "start_backup", start, end)])
        self.assertEqual(state.tasks, ())
        self.assertEqual(state.snaps[self.KEY], (real, Snap(start, end, None, True)))

    def test_real_snapshot_supersedes_the_virtual_one(self) -> None:
        start, end = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
        real = Snap(NOW - timedelta(hours=1), None, None, False)
        state = dryrun.overlay(make_state(NOW, snaps={self.KEY: (real,)}), [row(1, "start_backup", start, end)])
        self.assertEqual(state.snaps[self.KEY], (real,))

    def test_finished_verify_sync_gc_prune(self) -> None:
        old = Snap(NOW - timedelta(days=2), NOW - timedelta(days=2), None, True)
        offsite = ("pbs-b.example.de", "store-b", "", "vm/100")
        rows = [
            row(1, "start_verify", NOW - timedelta(hours=3), NOW - timedelta(hours=2), node=""),
            row(
                2,
                "start_sync",
                NOW - timedelta(hours=3),
                NOW - timedelta(hours=1),
                node="",
                pbs_host="pbs-b.example.de",
                store="store-b",
                src_host=DS[0],
                src_store=DS[1],
            ),
            row(3, "start_gc", NOW - timedelta(hours=5), NOW - timedelta(hours=4), node="", grp=""),
            row(4, "prune", NOW - timedelta(minutes=30), NOW - timedelta(minutes=30), node=""),
        ]
        state = dryrun.overlay(make_state(NOW, snaps={self.KEY: (old,)}, last_gc_end=NOW - timedelta(days=9)), rows)
        self.assertEqual(state.snaps[self.KEY][0].verified, NOW - timedelta(hours=2))
        self.assertEqual(state.last_sync[offsite], NOW - timedelta(hours=1))
        self.assertEqual(state.datastores[0].last_gc_end, NOW - timedelta(hours=4))
        self.assertEqual(state.last_prune[self.KEY], NOW - timedelta(minutes=30))

    def test_virtual_verify_skips_in_progress_and_newer_real_failures(self) -> None:
        done = Snap(NOW - timedelta(days=2), NOW - timedelta(days=2), None, True)
        failed = Snap(NOW - timedelta(days=1), NOW - timedelta(days=1), None, True)
        running = Snap(NOW - timedelta(hours=4), None, None, True)
        rows = [row(1, "start_verify", NOW - timedelta(hours=3), NOW - timedelta(hours=2), node="")]
        failures = {self.KEY: {failed.time: NOW - timedelta(hours=1)}}  # failed after the virtual verify ended
        state = dryrun.overlay(make_state(NOW, snaps={self.KEY: (done, failed, running)}), rows, failures)
        self.assertEqual([s.verified for s in state.snaps[self.KEY]], [NOW - timedelta(hours=2), None, None])

    def test_a_virtual_verify_after_a_real_failure_clears_it(self) -> None:
        failed_at = NOW - timedelta(days=8)
        bad = Snap(NOW - timedelta(days=9), NOW - timedelta(days=9), None, True, failed_at)
        rows = [row(1, "start_verify", NOW - timedelta(hours=3), NOW - timedelta(hours=2), node="")]
        state = dryrun.overlay(make_state(NOW, snaps={self.KEY: (bad,)}), rows, {self.KEY: {bad.time: failed_at}})
        (snap,) = state.snaps[self.KEY]
        self.assertEqual((snap.verified, snap.verify_failed_at), (NOW - timedelta(hours=2), None))

    def test_rows_of_another_mode_are_not_laid_over(self) -> None:
        rows = [
            row(1, "start_backup", NOW - timedelta(minutes=5), NOW + timedelta(minutes=5), mode="active"),
            row(2, "start_backup", NOW - timedelta(hours=2), NOW - timedelta(hours=1), mode="active"),
        ]
        state = dryrun.overlay(make_state(NOW), rows)
        self.assertEqual((state.tasks, dict(state.snaps)), ((), {}))

    def test_aborted_and_old_effects_are_ignored(self) -> None:
        rows = [
            row(
                1,
                "start_backup",
                NOW - timedelta(hours=2),
                NOW - timedelta(hours=1),
                aborted_at=NOW - timedelta(hours=1),
            ),
            row(2, "start_backup", NOW - timedelta(days=9), NOW - timedelta(days=9) + timedelta(hours=1)),
        ]
        state = dryrun.overlay(make_state(NOW), rows)
        self.assertEqual((state.tasks, dict(state.snaps)), ((), {}))


if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from app import db
from app.services.conductor import observer
from app.web import sync


def setUpModule() -> None:
    db.init_db()


class DryRunTestCase(unittest.TestCase):
    def setUp(self) -> None:
        observer.reset()
        dryrun.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs,"
                " conductor_decisions RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.states: list[State] = []
        self.observed: list[datetime] = []

    def feed(self, *states: State) -> None:
        """observe_full returns these states one per tick (the last one repeats)."""
        self.states = list(states)

    def fake_observe(self, now: datetime) -> observer.Observation:
        self.observed.append(now)
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return observer.Observation(replace(state, now=now))

    def tick(self, now: datetime) -> None:
        with mock.patch.object(dryrun.observer, "observe_full", side_effect=self.fake_observe):
            dryrun.tick(now)

    def decisions(self) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_decisions ORDER BY id")
            return list(cur.fetchall())

    def test_tick_records_decision_once(self) -> None:
        self.feed(make_state(NOW, self.cid))
        self.tick(NOW)
        self.tick(NOW + timedelta(minutes=1))
        (d,) = self.decisions()
        self.assertEqual(
            (d["kind"], d["grp"], d["node"], d["reason"], d["mode"]),
            ("start_backup", "vm/100", "pve1", "due_daily", "dry_run"),
        )
        self.assertEqual((d["virtual_start"], d["virtual_end"]), (NOW, NOW + timedelta(seconds=600)))

    def test_virtual_backup_occupies_slot_next_tick(self) -> None:
        guests = [guest(100, cid=self.cid), guest(101, node="pve2", cid=self.cid, est_incremental_s=1200)]
        # a foreign backup holds one of the datastore's two slots (slow or not, a datastore takes two)
        foreign = Task("backup", DS, "", "vm/900", "pve9", None, NOW - timedelta(hours=1), False, None, "UPID:x")
        self.feed(make_state(NOW, self.cid, guests, slow=True, tasks=(foreign,)))
        self.tick(NOW)
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual([d["grp"] for d in self.decisions()], ["vm/100"])
        # Once the virtual backup has ended the slot is free, and vm/100 is not due again.
        self.tick(NOW + timedelta(minutes=11))
        self.tick(NOW + timedelta(minutes=12))
        self.assertEqual([d["grp"] for d in self.decisions()], ["vm/100", "vm/101"])

    def test_virtual_completion_lets_gc_start_after_virtual_prunes(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(*DS, mode="dry_run")
        key = (*DS, "", "vm/100")
        snaps = {key: (Snap(NOW - timedelta(hours=5), NOW - timedelta(hours=4), NOW - timedelta(hours=3), True),)}
        state = make_state(
            NOW, self.cid, [], ds_mode="dry_run", snaps=snaps, last_gc_end=NOW - timedelta(days=8),
            retention={key: {"keep-last": 4}},
        )  # fmt: skip
        self.feed(replace(state, clusters=()))
        for minute in range(4):
            self.tick(NOW + timedelta(minutes=minute))
        self.assertEqual([d["kind"] for d in self.decisions()], ["prune", "start_gc"])

    def test_real_snapshot_of_the_day_makes_the_guest_not_due(self) -> None:
        key = (*DS, "", "vm/100")
        # Finished (ended set): a snapshot with ended None is in progress and counts for nothing.
        today = Snap(DAY_START + timedelta(hours=1), DAY_START + timedelta(hours=2), None, True)
        self.feed(make_state(NOW, self.cid, snaps={key: (today,)}))
        self.tick(NOW)
        self.assertEqual(self.decisions(), [])

    def test_a_backup_does_not_abort_a_virtual_verify(self) -> None:
        db.set_conductor_datastore(*DS, mode="dry_run")
        key = (*DS, "", "vm/100")
        today = {key: (Snap(DAY_START + timedelta(hours=1), DAY_START + timedelta(hours=2), None, True),)}
        not_due = make_state(NOW, self.cid, slow=True, ds_mode="dry_run", snaps=today)
        due = replace(
            not_due,
            snaps={key: (Snap(DAY_START - timedelta(hours=2), DAY_START - timedelta(hours=1), None, True),)},
            last_prune={key: NOW},
        )
        self.feed(replace(not_due, last_prune={key: NOW}), due)
        self.tick(NOW)  # the snapshot is unverified: a verify starts
        self.tick(NOW + timedelta(minutes=1))  # the guest is due: the backup runs beside the verify
        rows = {d["kind"]: d for d in self.decisions()}
        self.assertEqual(sorted(rows), ["start_backup", "start_verify"])
        self.assertIsNone(rows["start_verify"]["aborted_at"])

    def test_a_real_backup_does_not_abort_a_virtual_verify_on_a_slow_dry_run_datastore(self) -> None:
        """A verify is never aborted for a backup, an observed running one neither."""
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(*DS, mode="dry_run")
        db.insert_conductor_decisions(
            [
                {
                    **row(0, "start_verify", NOW - timedelta(minutes=5), NOW + timedelta(hours=1)),
                    "node": "",
                    "cluster_id": None,
                }
            ]
        )
        backup = Task("backup", DS, "", "vm/101", "pve2", None, NOW - timedelta(minutes=1), False, self.cid, "UPID:b")
        self.feed(make_state(NOW, self.cid, [], slow=True, ds_mode="dry_run", tasks=(backup,)))
        self.tick(NOW)
        rows = {d["kind"]: d for d in self.decisions()}
        self.assertEqual(sorted(rows), ["start_verify"])
        self.assertIsNone(rows["start_verify"]["aborted_at"])

    def test_mode_off_records_nothing_and_asks_nothing(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.feed(make_state(NOW, self.cid))
        with mock.patch.object(observer, "fetch_running_tasks", side_effect=AssertionError("API call")):
            self.tick(NOW)
        self.assertEqual((self.observed, self.decisions()), ([], []))

    def test_scope_of_each_switch(self) -> None:
        """A cluster in dry run records backups, never the duties of a datastore that is off."""
        key = (*DS, "", "vm/100")
        snaps = {key: (Snap(NOW - timedelta(days=3), None, None, True),)}
        self.feed(make_state(NOW, self.cid, ds_mode="active", snaps=snaps, last_gc_end=NOW - timedelta(days=9)))
        self.tick(NOW)
        self.assertEqual([d["kind"] for d in self.decisions()], ["start_backup"])

    def test_old_rows_are_deleted(self) -> None:
        db.insert_conductor_decisions(
            [{**row(0, "prune", NOW - timedelta(days=15), NOW - timedelta(days=15)), "cluster_id": self.cid}]
        )
        self.feed(make_state(NOW, self.cid, []))
        self.tick(NOW)
        self.assertEqual(self.decisions(), [])


class NoWriteTests(unittest.TestCase):
    """The real observer with its read calls patched; any write call fails the test."""

    def setUp(self) -> None:
        observer.reset()
        dryrun.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_decisions RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        db.finalize_cluster_registration(
            {"cluster_slug": "pve-berlin", "api_user": "u@pve", "token_id": "t", "token_secret": "s", "fingerprint": ""}
        )
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}],
            [{"node_name": "pve1", "vmid": 100, "name": "vm100", "backup_kind": "daily", "last_backup_at": None}],
        )
        db.upsert_pbs_connection(
            self.cid,
            {"name": "pbs-a", "api_url": "https://pbs-a.example.de:8007", "api_token_id": "t", "api_token_secret": "s"},
        )
        pbs_id = db.list_pbs_connections(self.cid)[0]["id"]
        db.replace_pve_pbs_targets(
            self.cid,
            [
                {
                    "storage_id": "pbs-a",
                    "server": "pbs-a.example.de",
                    "fingerprint": "",
                    "datastore": "store-a",
                    "namespace": "",
                    "pbs_id": pbs_id,
                }
            ],
        )
        # stage 3: backups start only in the night window; this test's clock may be any hour of the day
        db.set_conductor_cluster(
            self.cid, mode="dry_run", default_storage="pbs-a", start_time="00:00", night_end="23:59"
        )
        db.set_conductor_datastore(*DS, mode="dry_run")

    def test_no_api_send_called(self) -> None:
        """The real observer and fetchers run against stubbed HTTP GETs; a
        write (api_send / api_upload, both through _send_body) fails the test."""
        from app.services import proxmox_progress

        proxmox_progress._cache.clear()
        answers = {
            "/api2/json/access/permissions": {"data": {"/system/tasks": {"Sys.Audit": True}}},
            "/api2/json/nodes/localhost/tasks": {"data": []},
            "/api2/json/nodes/pve1/tasks": {"data": []},
            "/api2/json/cluster/tasks": {"data": []},
            "/api2/json/config/datastore": {"data": [{"name": "store-a"}]},  # maintenance mode
            "/api2/json/admin/datastore/store-a/gc": {"data": {"store": "store-a"}},  # no GC in the history
        }
        asked: list[str] = []

        def fake_get(url: str, headers: dict, timeout: float) -> bytes:
            path = url.split("://", 1)[1].split("/", 1)[1].split("?")[0]
            asked.append("/" + path)
            return json.dumps(answers["/" + path]).encode()

        forbidden = AssertionError("write call to PVE/PBS")
        with (
            mock.patch("app.services.api_client._send", side_effect=fake_get),
            mock.patch("app.services.api_client._send_body", side_effect=forbidden),
        ):
            dryrun.tick(NOW)
            dryrun.tick(NOW + timedelta(minutes=1))
        self.assertEqual(
            set(asked),
            {"/api2/json/access/permissions", "/api2/json/nodes/localhost/tasks", "/api2/json/nodes/pve1/tasks",
             "/api2/json/cluster/tasks", "/api2/json/config/datastore", "/api2/json/admin/datastore/store-a/gc"},
        )  # fmt: skip
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT kind, grp FROM conductor_decisions ORDER BY id")
            # The GC is due too, but the (virtual) backup keeps the datastore busy.
            self.assertEqual([tuple(r.values()) for r in cur.fetchall()], [("start_backup", "vm/100")])


class LoopTests(unittest.TestCase):
    def setUp(self) -> None:
        sync._conductor_failure = None

    def test_a_raising_tick_does_not_kill_the_loop(self) -> None:
        ticks = []

        def boom(now: datetime, act=None) -> None:
            ticks.append(now)
            raise RuntimeError("observer exploded")

        sleeps = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > 3:
                raise asyncio.CancelledError

        with (
            mock.patch.object(sync.engine, "tick", side_effect=boom),
            mock.patch.object(sync.asyncio, "sleep", side_effect=fake_sleep),
            self.assertLogs(sync.logger, "ERROR") as logs,
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(sync.conductor_loop())
        self.assertEqual(len(ticks), 3)
        self.assertEqual(len(logs.output), 1)  # the same failure is logged once, not every minute
        self.assertEqual(sleeps[1:], [sync.CONDUCTOR_TICK_SECONDS] * 3)


class LoopGuardTests(unittest.TestCase):
    def test_a_failing_executor_does_not_end_the_loop(self) -> None:
        sleeps = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > 2:
                raise asyncio.CancelledError

        loop_calls = []

        class BrokenLoop:
            def run_in_executor(self, executor, fn):
                loop_calls.append(fn)
                raise RuntimeError("cannot schedule new futures after shutdown")

        with (
            mock.patch.object(sync.asyncio, "sleep", side_effect=fake_sleep),
            mock.patch.object(sync.asyncio, "get_event_loop", return_value=BrokenLoop()),
            self.assertLogs(sync.logger, "ERROR"),
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(sync.conductor_loop())
        self.assertEqual(len(loop_calls), 2)


class TimelineTests(unittest.TestCase):
    def setUp(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_decisions RESTART IDENTITY CASCADE")
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}, {"name": "pve2", "status": "online"}],
            [{"node_name": "pve1", "vmid": 100, "name": "vm100", "backup_kind": "daily", "last_backup_at": None}],
        )
        for cluster_id, name in ((self.cid, "pbs-a"), (self.cid, "pbs-a-again")):
            db.upsert_pbs_connection(
                cluster_id,
                {
                    "name": name,
                    "api_url": f"https://pbs-a.example.de:{8007 if name == 'pbs-a' else 8008}",
                    "api_token_id": "t",
                    "api_token_secret": "s",
                },
            )
        conns = db.list_pbs_connections(self.cid)
        self.pbs_id = conns[0]["id"]
        topology = {
            "columns": [[{"conn_id": self.pbs_id, "stores": [{"id": "ds1", "store": "store-a"}]}]],
            "edges": [],
        }
        db.save_cluster_topology(self.cid, json.dumps(topology))
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_events (vm_id, started_at, finished_at, status, source)"
                " SELECT id, %s, %s, 'ok', 'pbs' FROM vms WHERE vmid = 100",
                (NOW - timedelta(hours=10), NOW - timedelta(hours=9)),
            )
            conn.commit()
        for pbs_id in (c["id"] for c in conns):  # the same task, seen through both registrations
            db.upsert_pbs_tasks(
                pbs_id,
                [
                    {
                        "upid": "UPID:gc",
                        "kind": "gc",
                        "store": "store-a",
                        "ns": "",
                        "group": "",
                        "started": NOW - timedelta(hours=5),
                        "ended": NOW - timedelta(hours=4),
                        "ok": True,
                    }
                ],
            )
        db.insert_conductor_decisions(
            [
                {
                    **row(0, "start_backup", NOW - timedelta(hours=1), NOW + timedelta(hours=1)),
                    "cluster_id": self.cid,
                    "reason": "due_daily",
                },
                {
                    **row(0, "start_verify", NOW - timedelta(hours=2), NOW - timedelta(hours=1)),
                    "cluster_id": None,
                    "node": "",
                    "aborted_at": NOW - timedelta(hours=1),
                },
                {**row(0, "start_backup", NOW - timedelta(days=3), NOW - timedelta(days=3)), "cluster_id": self.cid},
            ]
        )

    def test_a_listed_backup_without_a_duration_is_over_not_running(self) -> None:
        # A PVE job backing up many guests: the snapshot is listed, the duration comes with the log of the whole
        # task. Seen live 2026-12-07 (the emergency jobs): every such guest was drawn as running until "now".
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO backup_events (vm_id, started_at, status, source, size_bytes)"
                " SELECT id, %s, 'ok', 'pbs', 1000 FROM vms WHERE vmid = 100",
                (NOW - timedelta(hours=2),),
            )
            cur.execute(
                "INSERT INTO backup_events (vm_id, started_at, status, source)"
                " SELECT id, %s, 'running', 'pve' FROM vms WHERE vmid = 100",
                (NOW - timedelta(minutes=5),),
            )
            conn.commit()
        data = dryrun.timeline(self.cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        runs = {r["start"]: r for r in data["real"] if r["kind"] == "backup" and r["lane"].startswith("node:")}
        over = runs[NOW - timedelta(hours=2)]
        self.assertEqual((over["end"], over["end_unknown"], over["ok"]), (NOW - timedelta(hours=2), True, True))
        still = runs[NOW - timedelta(minutes=5)]
        self.assertEqual((still["end"], still["end_unknown"], still["ok"]), (None, False, None))

    def test_a_backup_on_a_datastore_names_the_node_of_its_guest(self) -> None:
        # the datastore's lane draws each node's backups on a line of their own: read from the guest list
        db.upsert_pbs_tasks(
            self.pbs_id,
            [
                {"upid": f"UPID:b{vmid}", "kind": "backup", "store": "store-a", "ns": "", "group": f"vm/{vmid}",
                 "started": NOW - timedelta(hours=10), "ended": NOW - timedelta(hours=9), "ok": True}
                for vmid in (100, 999)  # vm/100 has this cluster's backup run at that time (setUp)
            ],
        )  # fmt: skip
        here = ({("pbs-a.example.de", "store-a", "")}, set())  # the namespace this cluster's PVE writes into
        with mock.patch.object(dryrun, "guest_places", return_value=here):
            data = dryrun.timeline(self.cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        node = {r["group"]: r["node"] for r in data["real"] if r["kind"] == "backup" and r["lane"].startswith("ds:")}
        self.assertEqual(node, {"vm/100": "pve1", "vm/999": ""})  # not this cluster's guest: no node
        self.assertEqual({r["node"] for r in data["real"] if r["kind"] == "gc"}, {""})

    def test_a_datastores_health_is_that_of_the_clusters_places_in_the_last_ticks_state(self) -> None:
        from conductor_factories import ds, snap, state

        from app.services.conductor import engine

        key = ("pbs-a.example.de", "store-a")
        d = ds(key, last_gc_end=NOW - timedelta(days=30))
        snaps = {
            (*key, "", "vm/100"): (snap(NOW - timedelta(days=1), verified=NOW),),
            (*key, "other", "vm/100"): (snap(NOW - timedelta(days=9)),),  # another cluster's namespace
        }
        tick = replace(state([], datastores=[d], snaps=snaps), now=NOW)
        here = ({(*key, "")}, {(*key, "other")})
        with mock.patch.object(dryrun, "guest_places", return_value=here), mock.patch.object(engine, "last_state", return_value=tick):  # fmt: skip
            health = dryrun.timeline(self.cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)[
                "ds_health"
            ]
        self.assertEqual((health[key]["verify"]["all"], health[key]["verify"]["pct"]), (1, 100))
        self.assertEqual(health[key]["gc"]["level"], "critical")
        with mock.patch.object(engine, "last_state", return_value=None):  # before the first tick: nothing is said
            data = dryrun.timeline(self.cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        self.assertEqual(data["ds_health"], {})

    def test_the_disks_a_pull_finds_at_its_target_come_from_the_targets_listing(self) -> None:
        # an unfinished snapshot at the target (no manifest: no size), as the listing parser hands it on
        from app.services.pbs import _guest_snapshots as parse_snapshots

        at = NOW - timedelta(days=5)
        listed = parse_snapshots(
            [{"backup-type": "vm", "backup-id": "100", "backup-time": int(at.timestamp()),
              "files": [{"filename": "drive-scsi5.img.fidx"}, {"filename": "drive-scsi4.img.fidx"},
                        {"filename": "qemu-server.conf.blob"}]}]
        )  # fmt: skip
        db.replace_pbs_snapshots(self.pbs_id, {("store-a", "off"): listed})
        own = {"snapshot_time": at, "pbs_host": "pbs-a.example.de", "store": "store-a", "ns": "off", "grp": "vm/100"}
        hosts = {self.pbs_id: "pbs-a.example.de"}
        self.assertEqual(dryrun._pulled_there(own, hosts), {"drive-scsi5.img.fidx", "drive-scsi4.img.fidx"})
        self.assertEqual(dryrun._pulled_there(own | {"grp": "vm/101"}, hosts), set())

    def test_timeline_shape(self) -> None:
        data = dryrun.timeline(self.cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        self.assertEqual(
            set(data),
            {
                "now",
                "since",
                "until",
                "lanes",
                "real",
                "virtual",
                "decisions",
                "active_decisions",
                "own_recent",
                "ds_health",
                "guest_name",
            },
        )
        self.assertEqual(
            [(lane["id"], lane["kind"], lane["label"]) for lane in data["lanes"]],
            [
                ("node:pve1", "node", "pve1"),
                ("node:pve2", "node", "pve2"),
                ("ds:pbs-a.example.de/store-a", "datastore", "pbs-a.example.de/store-a"),
            ],
        )
        real = sorted((r["lane"], r["kind"], r["group"], r["guest"], r["ok"]) for r in data["real"])
        self.assertEqual(
            real,
            [("ds:pbs-a.example.de/store-a", "gc", "", None, True), ("node:pve1", "backup", "vm/100", "vm100", True)],
        )
        virtual = sorted((v["lane"], v["kind"], v["guest"], v["reason"], v["aborted"]) for v in data["virtual"])
        self.assertEqual(
            virtual,
            [
                ("ds:pbs-a.example.de/store-a", "backup", "vm100", "due_daily", False),
                ("ds:pbs-a.example.de/store-a", "verify", "vm100", "", True),
                ("node:pve1", "backup", "vm100", "due_daily", False),
            ],
        )
        bar = next(v for v in data["virtual"] if v["lane"] == "node:pve1")
        self.assertEqual(
            (bar["start"], bar["end"], bar["group"]), (NOW - timedelta(hours=1), NOW + timedelta(hours=1), "vm/100")
        )

    def test_decisions_are_one_entry_per_decision_with_the_abort_reason(self) -> None:
        stopped = NOW - timedelta(hours=1)
        db.insert_conductor_decisions(
            [
                {
                    **row(0, "abort", stopped, stopped),
                    "cluster_id": None,
                    "node": "",
                    "reason": "backup_due",
                    "upid": "virtual:2",
                }
            ]
        )
        data = dryrun.timeline(self.cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        by_id = {d["id"]: d for d in data["decisions"]}
        self.assertEqual(sorted(by_id), [1, 2])  # the abort row is the end of decision 2, not a decision of its own
        backup = by_id[1]
        self.assertEqual(
            sorted(backup["lanes"]), ["ds:pbs-a.example.de/store-a", "node:pve1"]
        )  # two bars, one decision
        self.assertEqual((backup["kind"], backup["host"], backup["store"], backup["node"]), ("backup", *DS, "pve1"))
        self.assertEqual(backup["decided_at"], NOW - timedelta(hours=1))
        self.assertEqual((by_id[2]["aborted"], by_id[2]["abort_reason"]), (True, "backup_due"))
        self.assertEqual(by_id[1]["abort_reason"], "")

    def test_timeline_shows_only_dry_run_rows(self) -> None:
        db.insert_conductor_decisions(
            [{**row(0, "start_gc", NOW - timedelta(minutes=5), NOW + timedelta(hours=1)), "mode": "active"}]
        )
        data = dryrun.timeline(self.cid, NOW - timedelta(hours=24), NOW + timedelta(hours=12), now=NOW)
        self.assertNotIn("gc", {d["kind"] for d in data["decisions"]})

    def test_dry_run_since_is_stamped_when_the_switch_goes_to_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertIsNone(db.get_conductor_cluster(self.cid)["dry_run_since"])
        db.set_conductor_cluster(self.cid, mode="dry_run")
        first = db.get_conductor_cluster(self.cid)["dry_run_since"]
        self.assertIsNotNone(first)
        db.set_conductor_cluster(self.cid, mode="dry_run", start_time=time(19, 0))  # saved again: kept
        self.assertEqual(db.get_conductor_cluster(self.cid)["dry_run_since"], first)
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertIsNone(db.get_conductor_cluster(self.cid)["dry_run_since"])
        db.set_conductor_datastore(*DS, mode="dry_run")
        self.assertIsNotNone(db.get_conductor_datastore(*DS)["dry_run_since"])
        db.set_conductor_datastore(*DS, slow=True)  # another field: no change of the stamp
        stamp = db.get_conductor_datastore(*DS)["dry_run_since"]
        db.set_conductor_datastore(*DS, mode="off")
        self.assertIsNone(db.get_conductor_datastore(*DS)["dry_run_since"])
        self.assertIsNotNone(stamp)

    def test_running_decisions_in_one_query(self) -> None:
        db.insert_conductor_decisions(
            [
                {
                    **row(0, "start_gc", NOW - timedelta(minutes=5), NOW + timedelta(hours=1)),
                    "cluster_id": None,
                    "mode": "active",
                }
            ]
        )
        self.assertEqual([r["kind"] for r in db.list_running_decisions(NOW, mode="active")], ["start_gc"])
        rows = db.list_running_decisions(NOW)
        self.assertEqual(
            [(r["cluster_id"], r["kind"]) for r in rows], [(self.cid, "start_backup")]
        )  # verify aborted, one over

    def test_the_stamp_is_set_in_the_statement_that_sets_the_mode(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="x")
        row = db.get_conductor_cluster(self.cid)
        self.assertIsNotNone(row["dry_run_since"])
        db.set_conductor_datastore("new.example.de", "s", mode="dry_run")  # a row created in dry run is stamped too
        self.assertIsNotNone(db.get_conductor_datastore("new.example.de", "s")["dry_run_since"])
