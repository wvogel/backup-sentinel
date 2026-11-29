"""The conductor's cycle: one observation, a real plan on the state exactly as
observed (its `active` datastores' actions go to the executor) and a dry-run
plan on the overlay (recorded) — virtual and real tasks never share a plan,
and one tick runs at a time."""

import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from test_conductor_dryrun import DAY_START, DS, NOW, make_state

from app import db
from app.services.conductor import dryrun, engine, observer
from app.services.conductor.model import Action, Snap, State, Task

KEY = (*DS, "", "vm/100")


def setUpModule() -> None:
    db.init_db()


def running_backup(cid: int, start: datetime, end: datetime, **kw) -> dict:
    """A dry-run decision whose virtual backup runs at NOW on DS."""
    return {
        "decided_at": start,
        "cluster_id": cid,
        "pbs_host": DS[0],
        "store": DS[1],
        "ns": "",
        "grp": "vm/100",
        "node": "pve1",
        "kind": "start_backup",
        "reason": "due_daily",
        "virtual_start": start,
        "virtual_end": end,
        "mode": "dry_run",
        "upid": "",
        "route_id": None,
        "aborted_at": None,
        "ended": False,
        "src_host": "",
        "src_store": "",
    } | kw


class EngineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        observer.reset()
        dryrun.reset()
        engine.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs,"
                " conductor_decisions RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        self.state: State | None = None
        self.observed: list[datetime] = []
        self.acted: list[list[Action]] = []

    def fake_observe(self, now: datetime) -> observer.Observation:
        self.observed.append(now)
        return observer.Observation(replace(self.state, now=now))

    def act(self, actions: list[Action], obs: observer.Observation, now: datetime) -> None:
        self.acted.append(list(actions))

    def tick(self, now: datetime = NOW, act=None) -> None:
        with mock.patch.object(engine.observer, "observe_full", side_effect=self.fake_observe):
            engine.tick(now, act=self.act if act is None else act)

    def decisions(self) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_decisions ORDER BY id")
            return list(cur.fetchall())

    def active_ds_dry_run_cluster(self, **kw) -> State:
        """The datastore conducted for real, its cluster in dry run."""
        db.set_conductor_cluster(self.cid, mode="dry_run")
        db.set_conductor_datastore(*DS, mode="active")
        return make_state(NOW, self.cid, ds_mode="active", **kw)

    def acted_actions(self) -> list[Action]:
        return [a for batch in self.acted for a in batch]


class SwitchTests(EngineTestCase):
    def test_nothing_runs_without_a_switch(self) -> None:
        self.state = make_state(NOW, self.cid)
        self.tick()
        self.assertEqual((self.observed, self.acted, self.decisions()), ([], [], []))
        self.assertIsNone(engine.last())

    def test_dry_run_only_still_records_decisions(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        self.tick()
        self.tick(NOW + timedelta(minutes=1))
        (d,) = self.decisions()
        self.assertEqual((d["kind"], d["grp"], d["mode"]), ("start_backup", "vm/100", "dry_run"))
        self.assertEqual(self.acted_actions(), [])  # nothing is active: nothing for the executor
        obs, real = engine.last()
        self.assertEqual(obs.state.now, NOW + timedelta(minutes=1))
        # The real plan sees no virtual backup: the guest is still due there.
        self.assertEqual([a.kind for a in real], ["start_backup"])

    def test_dryrun_tick_is_the_engine_tick(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        with mock.patch.object(engine.observer, "observe_full", side_effect=self.fake_observe):
            dryrun.tick(NOW)
        self.assertEqual([d["kind"] for d in self.decisions()], ["start_backup"])
        self.assertIsNotNone(engine.last())


class RealAndVirtualTests(EngineTestCase):
    def test_active_datastore_with_dry_run_cluster(self) -> None:
        """A virtual backup on the datastore neither blocks its real GC nor its real verify."""
        old = Snap(NOW - timedelta(days=3), NOW - timedelta(days=3), None, True)  # finished, unverified
        today = Snap(DAY_START + timedelta(hours=1), DAY_START + timedelta(hours=2), None, True)
        db.insert_conductor_decisions([running_backup(self.cid, NOW - timedelta(minutes=5), NOW + timedelta(hours=1))])
        # The overlay shows the virtual backup running on DS.
        overlaid = dryrun.overlay(make_state(NOW, self.cid), db.list_conductor_decisions(NOW - timedelta(days=8)))
        self.assertEqual([t.upid for t in overlaid.tasks], ["virtual:1"])

        self.state = self.active_ds_dry_run_cluster(snaps={KEY: (old, today)})
        self.tick()
        self.state = self.active_ds_dry_run_cluster(snaps={KEY: (today,)}, last_gc_end=NOW - timedelta(days=9))
        self.tick(NOW + timedelta(minutes=1))
        kinds = [a.kind for a in self.acted_actions()]
        self.assertEqual(kinds, ["start_verify", "start_gc"])
        self.assertTrue(all(a.ds == DS for a in self.acted_actions()))
        self.assertFalse(any(a.upid.startswith(dryrun.VIRTUAL_PREFIX) for a in self.acted_actions()))
        _, real = engine.last()
        self.assertIn("start_gc", [a.kind for a in real])
        # The active datastore gets no dry-run rows: only the virtual backup inserted above.
        self.assertEqual([d["kind"] for d in self.decisions()], ["start_backup"])

    def test_a_virtual_backup_does_not_abort_a_real_slow_verify(self) -> None:
        db.insert_conductor_decisions([running_backup(self.cid, NOW - timedelta(minutes=5), NOW + timedelta(hours=1))])
        verify = Task("verify", DS, "", "vm/100", "", None, NOW - timedelta(minutes=10), True, upid="UPID:pbs:verify")
        today = Snap(DAY_START + timedelta(hours=1), DAY_START + timedelta(hours=2), None, True)
        self.state = self.active_ds_dry_run_cluster(slow=True, tasks=(verify,), snaps={KEY: (today,)})
        self.tick()
        self.assertEqual(self.acted, [[]])
        _, real = engine.last()
        self.assertFalse(any(a.kind == "abort" for a in real))
        # Nor does the dry run record an abort of the real task.
        self.assertFalse(any(d["kind"] == "abort" for d in self.decisions()))

    def test_no_abort_for_a_backup_that_is_not_started(self) -> None:
        """The real plan makes room on the slow datastore for a due backup of the
        dry-run cluster; that backup is never started in stage 2, so neither is the abort."""
        verify = Task("verify", DS, "", "vm/100", "", None, NOW - timedelta(minutes=10), True, upid="UPID:pbs:verify")
        self.state = self.active_ds_dry_run_cluster(slow=True, tasks=(verify,))
        self.tick()
        _, real = engine.last()
        self.assertEqual(sorted(a.kind for a in real), ["abort", "start_backup"])
        self.assertEqual(self.acted, [[]])

    def test_cluster_kinds_are_never_acted_on(self) -> None:
        state = self.active_ds_dry_run_cluster()
        # Even a cluster the state calls active: backups and syncs stay out of stage 2.
        (c,) = state.clusters
        self.state = replace(state, clusters=(replace(c, mode="active"),))
        self.tick()
        _, real = engine.last()
        self.assertIn("start_backup", [a.kind for a in real])
        self.assertFalse(any(a.kind in ("start_backup", "start_sync") for a in self.acted_actions()))


class ActiveActionsTests(unittest.TestCase):
    """engine.active_actions (pure)."""

    def test_filter(self) -> None:
        other = ("pbs-b.example.de", "store-b")
        state = make_state(NOW, ds_mode="active")
        state = replace(
            state,
            datastores=(*state.datastores, replace(state.datastores[0], key=other, mode="dry_run")),
            tasks=(
                Task("verify", DS, "", "vm/100", "", None, NOW, True, upid="UPID:a"),
                Task("verify", other, "", "vm/100", "", None, NOW, True, upid="UPID:b"),
            ),
        )
        actions = [
            Action("start_gc", DS),
            Action("start_gc", other),
            Action("start_verify", DS, group="vm/100"),
            Action("prune", DS, group="vm/100", keep={"keep-last": 3}),
            Action("start_backup", DS, group="vm/100", cluster_id=1),
            Action("start_sync", DS, group="vm/100", src=other),
            Action("abort", DS, upid="UPID:a", reason="window_end"),
            Action("abort", other, upid="UPID:b", reason="window_end"),
            Action("abort", DS, upid="virtual:7", reason="window_end"),
            Action("abort", DS, upid="UPID:unknown", reason="window_end"),
            Action("abort", DS, upid="UPID:a", reason="backup_due"),  # for a backup not started
        ]
        self.assertEqual(
            engine.active_actions(actions, state),
            [actions[0], actions[2], actions[3], actions[6]],
        )


class LockTests(EngineTestCase):
    def test_second_tick_without_the_lock_does_nothing(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s) AS ok", (engine.CONDUCTOR_LOCK_ID,))
            self.assertTrue(cur.fetchone()["ok"])
            try:
                with self.assertLogs(engine.logger, "INFO") as logs:
                    self.tick()
                    self.tick(NOW + timedelta(minutes=1))
            finally:
                cur.execute("SELECT pg_advisory_unlock(%s)", (engine.CONDUCTOR_LOCK_ID,))
                conn.commit()
        self.assertEqual((self.observed, self.decisions()), ([], []))
        self.assertEqual(len(logs.output), 1)  # logged once, not every minute
        self.tick(NOW + timedelta(minutes=2))  # the lock is free again
        self.assertEqual(len(self.decisions()), 1)

    def test_the_lock_is_released_after_a_failing_tick(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        with mock.patch.object(engine.observer, "observe_full", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                engine.tick(NOW)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s) AS ok", (engine.CONDUCTOR_LOCK_ID,))
            self.assertTrue(cur.fetchone()["ok"])
            cur.execute("SELECT pg_advisory_unlock(%s)", (engine.CONDUCTOR_LOCK_ID,))
            conn.commit()


class IsolationTests(EngineTestCase):
    def test_a_failing_act_does_not_stop_the_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        with self.assertRaises(RuntimeError):
            self.tick(act=mock.Mock(side_effect=RuntimeError("executor exploded")))
        self.assertEqual([d["kind"] for d in self.decisions()], ["start_backup"])

    def test_a_failing_dry_run_does_not_stop_act(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        db.set_conductor_datastore(*DS, mode="active")
        today = Snap(DAY_START + timedelta(hours=1), DAY_START + timedelta(hours=2), NOW, True)
        self.state = make_state(
            NOW, self.cid, ds_mode="active", snaps={KEY: (today,)}, last_gc_end=NOW - timedelta(days=9)
        )
        with mock.patch.object(engine.dryrun, "record", side_effect=RuntimeError("dry run exploded")):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.assertIn("start_gc", [a.kind for a in self.acted_actions()])
        self.assertIsNotNone(engine.last())

    def test_rows_of_another_mode_are_not_overlaid(self) -> None:
        """Rows of another mode are invisible to the dry run's overlay."""
        db.set_conductor_cluster(self.cid, mode="dry_run")
        db.insert_conductor_decisions(
            [running_backup(self.cid, NOW - timedelta(minutes=5), NOW + timedelta(hours=1), mode="active")]
        )
        self.state = make_state(NOW, self.cid)
        self.tick()
        # The 'active' row does not occupy the guest virtually: the dry run still decides its backup.
        self.assertEqual([(d["kind"], d["mode"]) for d in self.decisions()], [
            ("start_backup", "active"), ("start_backup", "dry_run"),
        ])  # fmt: skip
