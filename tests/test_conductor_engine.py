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
        # The real plan runs with every non-active cluster off: no backup in stage 2.
        self.assertEqual(real, [])
        self.assertEqual(obs.state.clusters[0].mode, "dry_run")  # the observation is kept as observed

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

    def test_a_due_guest_of_a_dry_run_cluster_does_not_delay_real_gc_or_verify(self) -> None:
        """The real plan runs with every cluster that is not active switched off:
        the due guest takes no slot there, while the dry run still records its backup."""
        old = Snap(NOW - timedelta(days=3), NOW - timedelta(days=3), None, True)  # finished, unverified
        self.state = self.active_ds_dry_run_cluster(slow=True, snaps={KEY: (old,)})
        self.tick()
        self.state = self.active_ds_dry_run_cluster(slow=True, last_gc_end=NOW - timedelta(days=9))
        engine.reset()
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual([a.kind for a in self.acted_actions()], ["start_verify", "start_gc"])
        _, real = engine.last()
        self.assertFalse(any(a.kind in ("start_backup", "start_sync") for a in real))
        self.assertEqual([(d["kind"], d["grp"]) for d in self.decisions()], [("start_backup", "vm/100")])

    def test_an_own_verify_yields_to_an_observed_backup(self) -> None:
        """A backup a PVE job started on the slow active datastore: the own verify is aborted."""
        verify = Task("verify", DS, "", "vm/100", "", None, NOW - timedelta(minutes=10), True, upid="UPID:pbs:verify")
        backup = Task(
            "backup", DS, "", "vm/101", "pve2", None, NOW - timedelta(minutes=1), False, self.cid, "UPID:pve2:b"
        )
        today = Snap(DAY_START + timedelta(hours=1), DAY_START + timedelta(hours=2), None, True)
        self.state = self.active_ds_dry_run_cluster(slow=True, tasks=(verify, backup), snaps={KEY: (today,)})
        self.tick()
        self.assertEqual(
            [(a.kind, a.upid, a.reason) for a in self.acted_actions()], [("abort", "UPID:pbs:verify", "backup_due")]
        )


class ActiveActionsTests(unittest.TestCase):
    """engine.active_actions (pure)."""

    OTHER = ("pbs-b.example.de", "store-b")

    def state(self, *tasks: Task) -> State:
        state = make_state(NOW, ds_mode="active")
        return replace(
            state,
            datastores=(*state.datastores, replace(state.datastores[0], key=self.OTHER, mode="dry_run")),
            tasks=tasks,
        )

    def test_datastore_kinds_only_on_active_datastores(self) -> None:
        actions = [
            Action("start_gc", DS),
            Action("start_gc", self.OTHER),
            Action("start_verify", DS, group="vm/100"),
            Action("prune", DS, group="vm/100", keep={"keep-last": 3}),
        ]
        self.assertEqual(engine.active_actions(actions, self.state()), [actions[0], actions[2], actions[3]])

    def test_cluster_kinds_are_never_acted_on(self) -> None:
        """Second line of defence: a plan with backups and syncs (the real plan has none in stage 2)."""
        actions = [
            Action("start_backup", DS, group="vm/100", node="pve1", cluster_id=1),
            Action("start_sync", DS, group="vm/100", src=self.OTHER, route_id=1),
            Action("start_gc", DS),
        ]
        self.assertEqual(engine.active_actions(actions, self.state()), [actions[2]])

    def test_aborts_only_of_an_own_verify_on_an_active_datastore(self) -> None:
        state = self.state(
            Task("verify", DS, "", "vm/100", "", None, NOW, True, upid="UPID:own-verify"),
            Task("verify", DS, "", "vm/101", "", None, NOW, False, upid="UPID:foreign-verify"),
            Task("gc", DS, "", "", "", None, NOW, True, upid="UPID:own-gc"),
            Task("verify", self.OTHER, "", "vm/100", "", None, NOW, True, upid="UPID:dry-run-ds"),
        )
        actions = [
            Action("abort", DS, upid="UPID:own-verify", reason="backup_due"),
            Action("abort", DS, upid="UPID:foreign-verify", reason="backup_due"),
            Action("abort", DS, upid="UPID:own-gc", reason="backup_due"),
            Action("abort", self.OTHER, upid="UPID:dry-run-ds", reason="backup_due"),
            Action("abort", DS, upid="virtual:7", reason="backup_due"),
            Action("abort", DS, upid="UPID:unknown", reason="backup_due"),
        ]
        self.assertEqual(engine.active_actions(actions, state), [actions[0]])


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


class LockAliveTests(EngineTestCase):
    def test_act_is_skipped_when_the_lock_connection_is_gone(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        with (
            mock.patch.object(db.AdvisoryLock, "alive", return_value=False),
            self.assertLogs(engine.logger, "WARNING") as logs,
        ):
            self.tick()
            self.tick(NOW + timedelta(minutes=1))
        self.assertEqual(self.acted, [])
        self.assertEqual(len(logs.output), 1)  # logged once
        self.assertEqual([d["kind"] for d in self.decisions()], ["start_backup"])  # the dry run still records
        self.tick(NOW + timedelta(minutes=2))
        self.assertEqual(self.acted, [[]])

    def test_alive_on_a_held_lock(self) -> None:
        with db.advisory_lock(engine.CONDUCTOR_LOCK_ID) as lock:
            self.assertTrue(lock.acquired)
            self.assertTrue(lock.alive())


class FailureTests(EngineTestCase):
    def test_a_failing_real_plan_does_not_stop_the_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        self.tick()
        self.assertIsNotNone(engine.last())
        with mock.patch.object(engine, "plan", side_effect=RuntimeError("planner exploded")):
            with self.assertRaises(RuntimeError):
                self.tick(NOW + timedelta(minutes=11))
        self.assertIsNone(engine.last())  # never silently the previous tick
        self.assertEqual(len(self.decisions()), 1)  # the dry run ran (nothing new due)
        self.assertEqual(self.acted, [[]])

    def test_a_second_failure_is_logged(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        with (
            mock.patch.object(engine, "plan", side_effect=RuntimeError("planner exploded")),
            mock.patch.object(engine.dryrun, "record", side_effect=ValueError("dry run exploded")),
            self.assertLogs(engine.logger, "ERROR") as logs,
        ):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.assertIn("dry run exploded", "\n".join(logs.output))

    def test_a_failing_observation_clears_last(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        self.state = make_state(NOW, self.cid)
        self.tick()
        with mock.patch.object(engine.observer, "observe_full", side_effect=RuntimeError("observer exploded")):
            with self.assertRaises(RuntimeError):
                engine.tick(NOW + timedelta(minutes=1))
        self.assertIsNone(engine.last())


class TrimTests(EngineTestCase):
    def test_old_decision_rows_are_trimmed_without_a_dry_run(self) -> None:
        """Only an active datastore (no dry run): the engine still deletes rows older than KEEP_DAYS."""
        old = NOW - timedelta(days=dryrun.KEEP_DAYS + 1)
        db.insert_conductor_decisions([running_backup(self.cid, old, old + timedelta(hours=1), mode="active")])
        self.state = self.active_ds_dry_run_cluster()
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertFalse(db.conductor_dry_run_active())
        self.tick()
        self.assertEqual(self.decisions(), [])

    def test_own_tasks_older_than_90_days_are_trimmed_except_protections_and_open_ones(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE conductor_tasks RESTART IDENTITY")
            conn.commit()
        old = NOW - timedelta(days=engine.OWN_TASK_KEEP_DAYS + 1)
        recent = NOW - timedelta(days=engine.OWN_TASK_KEEP_DAYS - 1)
        made = {}
        for name, kind, started, ended in (
            ("old_verify", "verify", old, True),
            ("old_gc", "gc", old, True),
            ("old_prune", "prune", old, True),
            ("old_protect", "protect", old, True),
            ("old_unprotect", "unprotect", old, True),
            ("old_open", "verify", old, False),
            ("recent_gc", "gc", recent, True),
        ):
            made[name] = db.record_own_task(pbs_host=DS[0], store=DS[1], kind=kind, started_at=started,
                                            upid=f"UPID:{name}")  # fmt: skip
            if ended:
                db.finish_own_task(made[name], ended_at=started + timedelta(minutes=5), ok=True)
        self.state = self.active_ds_dry_run_cluster()
        self.tick()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT upid FROM conductor_tasks")
            left = {row["upid"] for row in cur.fetchall()}
        self.assertEqual(left, {"UPID:old_protect", "UPID:old_unprotect", "UPID:old_open", "UPID:recent_gc"})


class VerifyWaitTests(EngineTestCase):
    """The groups whose verify waits for a write of them: for the Run tab, from the plan that applies."""

    def waiting_state(self, ds_mode: str) -> State:
        last_night = Snap(DAY_START + timedelta(minutes=10), DAY_START + timedelta(minutes=40), None, True)
        # 12:00, the next backup day starts 17:30: a verify of 6 h would still run then
        return make_state(NOW, self.cid, ds_mode=ds_mode, snaps={KEY: (last_night,)}, verify_est_s={KEY: 6 * 3600})

    def test_the_dry_run_waits_and_says_so(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        db.set_conductor_datastore(*DS, mode="dry_run")
        self.state = self.waiting_state("dry_run")
        self.tick()
        self.assertNotIn("start_verify", [d["kind"] for d in self.decisions()])
        self.assertEqual(engine.last_verify_waits(), {KEY: "backup"})

    def test_the_real_plan_does_not_wait_for_a_cluster_in_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="dry_run")
        db.set_conductor_datastore(*DS, mode="active")
        self.state = self.waiting_state("active")
        self.tick()
        self.assertIn("start_verify", [a.kind for a in self.acted_actions()])
        self.assertEqual(engine.last_verify_waits(), {})
