"""The restore gate (stage 5): a queued restore test from an active datastore waits while the planner says
so; dry run records, manual runs are never held, nothing switched on changes nothing. Neutral names only.
No restore is ever started here (the gate never starts one)."""

import logging
import os
import unittest
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from conductor_factories import NOW, ds, state, task

from app import db, db_conductor_restore, db_restore
from app.services.conductor import engine, observer, planner, restore_gate
from app.services.conductor.model import Action, RestoreWant

HOST = "pbs-a.example.com"
STORE = "store-a"
DSK = (HOST, STORE)
RECENT_GC = NOW - timedelta(days=1)


def setUpModule() -> None:
    db.init_db()


def plan_for(vmid=100, pbs="pbs-a", datastore=STORE, namespace="", guest_type="qemu"):
    return SimpleNamespace(
        source={"storage": "pbs-store", "src_vmid": vmid, "pbs": pbs, "datastore": datastore, "namespace": namespace},
        guest_type=guest_type,
    )


class GateCase(unittest.TestCase):
    def setUp(self) -> None:
        restore_gate.reset()
        engine.reset()
        observer.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs,"
                " conductor_cluster, conductor_decisions, conductor_tasks, conductor_switches RESTART IDENTITY CASCADE"
            )
            conn.commit()
        self.addCleanup(restore_gate.reset)
        self.addCleanup(engine.reset)
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.com:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.upsert_pbs_connection(
            self.cid,
            {"name": "pbs-a", "api_url": f"https://{HOST}:8007", "api_token_id": "a@pbs!t", "api_token_secret": "s"},
        )
        self.conn_id = db.list_pbs_connections(self.cid)[0]["id"]
        db.update_pbs_settings(self.cid, self.conn_id, "", "10.60.0.5")
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}],
            [
                {"node_name": "pve1", "vmid": 100, "name": "web", "backup_kind": "daily", "last_backup_at": None},
                {"node_name": "pve1", "vmid": 101, "name": "db", "backup_kind": "daily", "last_backup_at": None},
            ],
        )
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, vmid FROM vms")
            self.vm = {r["vmid"]: r["id"] for r in cur.fetchall()}
        dns = mock.patch.object(restore_gate, "_dns", return_value=set())
        dns.start()
        self.addCleanup(dns.stop)

    # --- helpers ---

    def mode(self, mode, key=DSK):
        db.set_conductor_datastore(*key, mode=mode)

    def tick(self, *, tasks=(), datastores=None, actions=(), at=NOW, **kw):
        st = state([], datastores=datastores or [ds(DSK, last_gc_end=RECENT_GC)], tasks=tasks, **kw)
        engine._set_last((observer.Observation(replace(st, now=at)), list(actions)))

    def queued(self, vmid=100, trigger="scheduled"):
        return db_restore.get_run(db_restore.create_run(self.vm[vmid], trigger=trigger))

    def rows(self):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_decisions ORDER BY id")
            return [dict(r) for r in cur.fetchall()]

    def gc_running(self):
        return [task("gc", ds_key=DSK)]


class GateTest(GateCase):
    def test_nothing_switched_on_is_never_held(self):
        run = self.queued()
        with mock.patch.object(engine, "last", side_effect=AssertionError("not to be read")):
            answer = restore_gate.check(run, plan_for(), now=NOW)
        self.assertEqual(answer, restore_gate.GateAnswer(hold=False, reason="", mode="off", group=None))
        self.assertEqual(self.rows(), [])

    def test_active_and_gc_running_holds_and_records_once(self):
        self.mode("active")
        self.tick(tasks=self.gc_running())
        run = self.queued()
        first = restore_gate.check(run, plan_for(), now=NOW)
        second = restore_gate.check(run, plan_for(), now=NOW + timedelta(minutes=1))
        self.assertTrue(first.hold and second.hold)
        self.assertEqual(
            (first.reason, first.mode, first.group), ("restore_wait_gc", "active", (HOST, STORE, "", "vm/100"))
        )
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0]["kind"], rows[0]["mode"], rows[0]["reason"], rows[0]["upid"], rows[0]["cluster_id"]),
            ("restore_test", "active", "restore_wait_gc", f"restore-run:{run['id']}", self.cid),
        )
        self.assertTrue(rows[0]["ended"])

    def test_dry_run_records_would_wait_and_does_not_hold(self):
        self.mode("dry_run")
        self.tick(tasks=self.gc_running(), datastores=[ds(DSK, mode="dry_run", last_gc_end=RECENT_GC)])
        answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertFalse(answer.hold)
        self.assertEqual(answer.reason, "restore_wait_gc")
        self.assertEqual([(r["mode"], r["reason"]) for r in self.rows()], [("dry_run", "restore_wait_gc")])

    def test_manual_run_is_recorded_but_not_held(self):
        self.mode("active")
        self.tick(tasks=self.gc_running())
        answer = restore_gate.check(self.queued(trigger="manual"), plan_for(), now=NOW)
        self.assertFalse(answer.hold)
        self.assertEqual([(r["kind"], r["reason"]) for r in self.rows()], [("restore_test_manual", "restore_wait_gc")])

    def test_a_held_run_is_skipped_without_its_plan_while_it_still_waits(self):
        """The queue asks a held run again without building its plan: still busy -> skipped; the datastore
        free, or the full question long ago -> the queue asks in full."""
        self.mode("active")
        run = self.queued()
        self.assertFalse(restore_gate.held_without_plan(run["id"], now=NOW))  # never asked
        self.tick(tasks=self.gc_running())
        self.assertTrue(restore_gate.check(run, plan_for(), now=NOW).hold)
        later = NOW + timedelta(minutes=1)
        self.assertTrue(restore_gate.held_without_plan(run["id"], now=later))
        self.assertEqual(restore_gate.queue_note(run["id"])["reason"], "restore_wait_gc")
        self.assertFalse(restore_gate.held_without_plan(run["id"], now=NOW + timedelta(minutes=31)))
        self.tick(at=later)  # the GC has ended
        self.assertFalse(restore_gate.held_without_plan(run["id"], now=later))
        other = self.queued(101)
        self.tick()
        self.assertFalse(restore_gate.check(other, plan_for(vmid=101), now=NOW).hold)
        self.assertFalse(restore_gate.held_without_plan(other["id"], now=NOW))  # was not held

    def test_a_free_datastore_lets_it_start_and_says_so(self):
        self.mode("active")
        self.tick()
        answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (False, "restore_start"))
        self.assertEqual([r["reason"] for r in self.rows()], ["restore_start"])

    def test_stale_tick_holds_only_active_sources(self):
        other = ("pbs-b.example.com", "store-b")
        db.upsert_pbs_connection(
            self.cid,
            {
                "name": "pbs-b",
                "api_url": f"https://{other[0]}:8007",
                "api_token_id": "a@pbs!t",
                "api_token_secret": "s",
            },
        )
        self.mode("active")
        self.mode("dry_run", other)
        self.tick(at=NOW - timedelta(minutes=4))
        held = restore_gate.check(self.queued(100), plan_for(100), now=NOW)
        free = restore_gate.check(self.queued(101), plan_for(101, pbs="pbs-b", datastore="store-b"), now=NOW)
        self.assertEqual((held.hold, held.reason), (True, "restore_wait_conductor_unknown"))
        self.assertEqual((free.hold, free.reason), (False, "restore_wait_conductor_unknown"))
        engine.reset()  # no tick at all
        self.assertEqual(
            restore_gate.check(self.queued(100), plan_for(100), now=NOW).reason, "restore_wait_conductor_unknown"
        )

    def test_a_tick_that_does_not_know_the_datastore_holds_an_active_one(self):
        self.mode("active")
        self.tick(datastores=[ds(("pbs-z", "store-z"))])
        answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_conductor_unknown"))

    def test_a_test_held_for_want_of_a_current_state_shows_no_reason(self):
        # "The state is not current" tells the reader nothing: the test waits, and its row says so.
        self.mode("active")
        engine.reset()
        answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_conductor_unknown"))
        self.assertIsNone(restore_gate.queue_note(100))

    def test_the_fresh_mode_counts_not_the_ticks(self):
        # The tick saw the datastore in dry run; it is active now: the run is held.
        self.mode("active")
        self.tick(tasks=self.gc_running(), datastores=[ds(DSK, mode="dry_run", last_gc_end=RECENT_GC)])
        self.assertTrue(restore_gate.check(self.queued(), plan_for(), now=NOW).hold)

    def test_last_plan_with_a_gc_start_holds(self):
        self.mode("active")
        self.tick(actions=[Action(kind="start_gc", ds=DSK)])
        answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_gc"))

    def test_last_plan_with_a_start_on_a_slow_datastore_holds(self):
        self.mode("active")
        self.tick(
            datastores=[ds(DSK, slow=True, last_gc_end=RECENT_GC)],
            actions=[Action(kind="start_verify", ds=DSK, group="vm/101")],
        )
        answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_busy_slow"))

    def test_the_read_task_of_a_restore_test_that_has_ended_does_not_hold_the_next_one(self):
        # the tick saw the PBS read task of run A; A ended since; B from the same slow datastore starts
        self.mode("active")
        slow = [ds(DSK, slow=True, last_gc_end=RECENT_GC)]
        reader = replace(task("restore", ds_key=DSK), ns="", group="vm/100")
        self.tick(datastores=slow, tasks=[reader])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO restore_runs (vm_id, trigger, status, result, started_at, finished_at, source_pbs,"
                " source_datastore, source_namespace) VALUES (%s, 'scheduled', 'cancelled', 'cancelled', %s, %s,"
                " 'pbs-a', %s, '')",
                (self.vm[100], NOW - timedelta(minutes=5), NOW + timedelta(seconds=20), STORE),
            )
            conn.commit()
        answer = restore_gate.check(self.queued(101), plan_for(101), now=NOW + timedelta(seconds=30))
        self.assertEqual((answer.hold, answer.reason), (False, "restore_start"))

    def test_a_read_task_nobody_of_ours_ended_still_holds_a_slow_datastore(self):
        self.mode("active")
        reader = replace(task("restore", ds_key=DSK), ns="", group="vm/100")
        self.tick(datastores=[ds(DSK, slow=True, last_gc_end=RECENT_GC)], tasks=[reader])
        answer = restore_gate.check(self.queued(101), plan_for(101), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_busy_slow"))

    def test_a_backup_the_last_plan_started_holds_only_a_slow_datastore(self):
        # stage 3: Backup Sentinel's own backup started a moment ago (not yet observed running)
        self.mode("active")
        backup = Action(kind="start_backup", ds=DSK, group="vm/101", node="pve1", cluster_id=self.cid)
        self.tick(datastores=[ds(DSK, slow=True, last_gc_end=RECENT_GC)], actions=[backup])
        answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_busy_slow"))
        restore_gate.reset()
        self.tick(datastores=[ds(DSK, last_gc_end=RECENT_GC)], actions=[backup])
        answer = restore_gate.check(self.queued(101), plan_for(101), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (False, "restore_start"))

    def test_source_resolves_through_a_connection_alias(self):
        self.mode("active")
        self.tick()
        answer = restore_gate.check(self.queued(), plan_for(pbs="10.60.0.5"), now=NOW)
        self.assertEqual(answer.group, (HOST, STORE, "", "vm/100"))
        self.assertEqual(answer.mode, "active")
        ct = restore_gate.source_key(
            {"pbs": "pbs-a", "datastore": STORE, "namespace": "prod"}, 7, "lxc", db.list_pbs_connections()
        )
        self.assertEqual(ct, (HOST, STORE, "prod", "ct/7"))

    def test_unresolved_source_is_not_held_and_logged_once(self):
        self.mode("active")
        self.tick(tasks=self.gc_running())
        run = self.queued()
        with self.assertLogs(restore_gate.logger, level=logging.INFO) as logs:
            a = restore_gate.check(run, plan_for(pbs="pbs-unknown.example.com"), now=NOW)
            b = restore_gate.check(run, plan_for(pbs="pbs-unknown.example.com"), now=NOW)
        self.assertFalse(a.hold or b.hold)
        lines = [r.getMessage() for r in logs.records]
        self.assertEqual(len(lines), 1)
        self.assertIn("alias", lines[0])
        self.assertEqual(self.rows(), [])

    def test_an_exception_after_the_mode_is_known_holds(self):
        self.mode("active")
        self.tick()
        with mock.patch.object(planner, "restore_verdict", side_effect=RuntimeError("boom")):
            answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_gate_error"))

    def test_an_exception_before_the_mode_is_known_does_not_hold(self):
        self.mode("active")
        with mock.patch.object(db, "list_pbs_connections", side_effect=RuntimeError("boom")):
            answer = restore_gate.check(self.queued(), plan_for(), now=NOW)
        self.assertFalse(answer.hold)

    def test_a_reason_change_writes_a_new_row_and_24h_renews(self):
        self.mode("active")
        run = self.queued()
        self.tick(tasks=self.gc_running())
        restore_gate.check(run, plan_for(), now=NOW)
        self.tick(tasks=[task("prune", 100, ds_key=DSK)])
        restore_gate.check(run, plan_for(), now=NOW + timedelta(minutes=1))
        self.tick(tasks=[task("prune", 100, ds_key=DSK)], at=NOW + timedelta(hours=2))
        restore_gate.check(run, plan_for(), now=NOW + timedelta(hours=2))  # same reason: no new row
        self.assertEqual([r["reason"] for r in self.rows()], ["restore_wait_gc", "restore_wait_prune"])
        later = NOW + timedelta(hours=25)
        self.tick(tasks=[task("prune", 100, ds_key=DSK)], at=later)
        restore_gate.check(run, plan_for(), now=later)
        self.assertEqual([r["reason"] for r in self.rows()][-1], "restore_wait_prune")
        self.assertEqual(len(self.rows()), 3)

    def test_held_reason_is_logged_once_per_change(self):
        self.mode("active")
        self.tick(tasks=self.gc_running())
        run = self.queued()
        with self.assertLogs(restore_gate.logger, level=logging.INFO) as logs:
            restore_gate.check(run, plan_for(), now=NOW)
            restore_gate.check(run, plan_for(), now=NOW + timedelta(minutes=1))
        self.assertEqual(
            [r.getMessage() for r in logs.records], [f"restore run {run['id']} held by the conductor: restore_wait_gc"]
        )

    # --- review fixes ---

    def test_a_tick_in_progress_does_not_flip_the_answer(self):
        # engine sets its last tick to None while it observes: the gate keeps the last one it saw (I1).
        self.mode("active")
        self.tick(tasks=self.gc_running())
        run = self.queued()
        restore_gate.check(run, plan_for(), now=NOW)
        engine._set_last(None)
        answer = restore_gate.check(run, plan_for(), now=NOW + timedelta(seconds=40))
        self.assertEqual((answer.hold, answer.reason), (True, "restore_wait_gc"))
        self.assertEqual([r["reason"] for r in self.rows()], ["restore_wait_gc"])
        stale = restore_gate.check(run, plan_for(), now=NOW + restore_gate.GATE_MAX_AGE + timedelta(seconds=1))
        self.assertEqual(stale.reason, "restore_wait_conductor_unknown")

    def test_a_test_held_for_a_day_is_notified_once(self):
        from app.services import notifications

        self.mode("active")
        run = self.queued()
        with mock.patch.object(notifications, "notify_conductor") as notify:
            for minutes in (0, 60, 23 * 60):
                self.tick(tasks=self.gc_running(), at=NOW + timedelta(minutes=minutes))
                restore_gate.check(run, plan_for(), now=NOW + timedelta(minutes=minutes))
            notify.assert_not_called()
            for minutes in (24 * 60, 25 * 60):
                self.tick(tasks=self.gc_running(), at=NOW + timedelta(minutes=minutes))
                restore_gate.check(run, plan_for(), now=NOW + timedelta(minutes=minutes))
        self.assertEqual(notify.call_count, 2)  # notify_conductor dedups per run (kind restore_held, detail = run)
        args, kwargs = notify.call_args
        self.assertEqual(args[:3], ("restore_held", f"{HOST}/{STORE}/vm/100", str(run["id"])))
        self.assertIn("store-a", kwargs["reason"])
        self.assertIn("restore_held", notifications._CONDUCTOR_FOREVER)  # once per run, for good

    def test_a_manual_or_dry_run_wait_is_never_notified(self):
        from app.services import notifications

        self.mode("dry_run")
        run = self.queued()
        with mock.patch.object(notifications, "notify_conductor") as notify:
            for hours in (0, 25):
                st_at = NOW + timedelta(hours=hours)
                self.tick(
                    tasks=self.gc_running(), datastores=[ds(DSK, mode="dry_run", last_gc_end=RECENT_GC)], at=st_at
                )
                restore_gate.check(run, plan_for(), now=st_at)
        notify.assert_not_called()

    def test_gate_max_age_covers_two_ticks_of_the_loop(self):
        from app.web import sync

        self.assertEqual(restore_gate.TICK_SECONDS, sync.CONDUCTOR_TICK_SECONDS)
        self.assertGreaterEqual(restore_gate.GATE_MAX_AGE, timedelta(seconds=2 * sync.CONDUCTOR_TICK_SECONDS))

    def test_an_earlier_queued_want_does_not_take_the_slot(self):
        # A (head of the queue, skipped by the disk check before the gate) must not hold B on a slow store (I2a).
        self.mode("active")
        a, b = self.queued(100), self.queued(101)
        want_a = RestoreWant(a["id"], (HOST, STORE, "", "vm/100"), self.cid, NOW, True)
        self.tick(datastores=[ds(DSK, slow=True, last_gc_end=RECENT_GC)], restore_queue=(want_a,))
        answer = restore_gate.check(b, plan_for(101), now=NOW)
        self.assertEqual((answer.hold, answer.reason), (False, "restore_start"))

    def test_a_finished_restore_still_in_the_tick_does_not_starve_a_due_gc(self):
        # The tick still shows the last restore run reading; drain knows nothing runs (M2).
        self.mode("active")
        earlier = task("restore", 100, ds_key=DSK, ours=False, upid="restore-run:999")
        self.tick(datastores=[ds(DSK, last_gc_end=NOW - timedelta(days=9))], tasks=[earlier])
        answer = restore_gate.check(self.queued(101), plan_for(101), now=NOW)
        self.assertEqual(answer.reason, "restore_wait_gc_due")


class RunningTasksTest(GateCase):
    def running(self, vmid=100, phase="restoring", pbs="pbs-a", ns=""):
        run_id = db_restore.create_run(self.vm[vmid])
        db_restore.update_run(
            run_id,
            status="running",
            started_at=NOW - timedelta(minutes=10),
            source_pbs=pbs,
            source_datastore=STORE,
            source_namespace=ns,
            phase=phase,
        )
        return run_id

    def test_running_tasks_only_while_reading(self):
        run_id = self.running(phase="restoring")
        tasks = restore_gate.running_tasks([], db.list_pbs_connections())
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(
            (t.kind, t.ds, t.ns, t.group, t.ours, t.upid),
            ("restore", DSK, "", "vm/100", False, f"restore-run:{run_id}"),
        )
        db_restore.update_run(run_id, phase="finalizing")  # a disk at 100 %, the next one still to read (I4)
        self.assertEqual(len(restore_gate.running_tasks([], db.list_pbs_connections())), 1)
        for phase in ("probing", "booting", "network"):
            db_restore.update_run(run_id, phase=phase)
            self.assertEqual(restore_gate.running_tasks([], db.list_pbs_connections()), [], phase)
        db_restore.update_run(run_id, phase=None)  # before the first named phase
        self.assertEqual(len(restore_gate.running_tasks([], db.list_pbs_connections())), 1)

    def test_running_task_not_doubled_by_the_pbs_reader(self):
        self.running()
        reader = task("restore", 100, ds_key=DSK, ours=False)
        self.assertEqual(restore_gate.running_tasks([reader], db.list_pbs_connections()), [])

    def test_a_probing_run_occupies_nothing(self):
        self.running(phase="probing")
        tasks = restore_gate.running_tasks([], db.list_pbs_connections())
        st = state([], datastores=[ds(DSK, last_gc_end=NOW - timedelta(days=8))], tasks=tasks)
        self.assertEqual([a.kind for a in planner.plan(st)], ["start_gc"])
        db_restore.update_run(db_conductor_restore.running_restore_sources()[0]["id"], phase="restoring")
        tasks = restore_gate.running_tasks([], db.list_pbs_connections())
        st = state([], datastores=[ds(DSK, last_gc_end=NOW - timedelta(days=8))], tasks=tasks)
        self.assertEqual(planner.plan(st), [])  # a reading restore test keeps the GC back

    def test_waiting_wants_follow_the_queue_and_forget_started_runs(self):
        self.mode("active")
        self.tick(tasks=self.gc_running())
        first, second = self.queued(100), self.queued(101)
        restore_gate.check(second, plan_for(101), now=NOW)
        restore_gate.check(first, plan_for(100), now=NOW)
        wants = restore_gate.waiting_wants(NOW)
        self.assertEqual([w.run_id for w in wants], [first["id"], second["id"]])  # queue order, not ask order
        self.assertIsInstance(wants[0], RestoreWant)
        self.assertEqual(wants[0].group, (HOST, STORE, "", "vm/100"))
        db_restore.update_run(first["id"], status="passed")  # started and finished
        self.assertEqual([w.run_id for w in restore_gate.waiting_wants(NOW)], [second["id"]])
        self.assertIsNone(restore_gate.queue_note(first["id"]))

    def test_a_want_not_asked_about_for_long_or_a_paused_queue_reserves_nothing(self):
        from app.services import restore_config

        self.mode("active")
        self.tick(tasks=self.gc_running())
        run = self.queued()
        restore_gate.check(run, plan_for(), now=NOW)
        self.assertEqual(len(restore_gate.waiting_wants(NOW + timedelta(minutes=4))), 1)
        self.assertEqual(restore_gate.waiting_wants(NOW + restore_gate.WANT_MAX_AGE + timedelta(minutes=1)), ())
        with mock.patch.object(restore_config, "queue_paused", return_value=True):
            self.assertEqual(restore_gate.waiting_wants(NOW), ())
        self.assertEqual(restore_gate.WANT_MAX_AGE, timedelta(minutes=5))

    def test_no_want_reserves_while_a_restore_runs(self):
        self.mode("active")
        self.tick(tasks=self.gc_running())
        restore_gate.check(self.queued(100), plan_for(100), now=NOW)
        running = db_restore.create_run(self.vm[101])
        db_restore.update_run(running, status="running")
        self.assertEqual(restore_gate.waiting_wants(NOW), ())  # I2b: the single slot is taken

    def test_the_reason_is_kept_over_an_app_start(self):
        """Right after a start the gate was not asked yet: the page shows the reason kept before it."""
        self.mode("active")
        self.tick(tasks=[task("gc", ds_key=DSK, upid="UPID:pbs-a:gc")])
        run = self.queued()
        restore_gate.check(run, plan_for(), now=NOW)
        before = restore_gate.queue_note(run["id"])
        saved = {}
        with (
            mock.patch.object(restore_gate.db, "save_settings", side_effect=saved.update),
            mock.patch.object(restore_gate, "_notes_saved", None),
        ):
            restore_gate.remember()
            restore_gate.remember()  # unchanged: nothing written again
        self.assertEqual(len(saved), 1)
        restore_gate.reset()  # the app start: nothing in memory
        with (
            mock.patch.object(restore_gate.db, "get_settings_dict", return_value=saved),
            mock.patch.object(restore_gate, "_remembered", None),
        ):
            # the kept reason names a task: no tick of this app run yet, so nobody knows whether it still runs
            with mock.patch.object(engine, "last", return_value=None):
                self.assertIsNone(restore_gate.queue_note(run["id"]))
            self.assertEqual(restore_gate.queue_note(run["id"]), before)  # a tick sees the task: said
            self.assertIsNone(restore_gate.queue_note(run["id"] + 1))
            with mock.patch.object(restore_gate, "_born", restore_gate._born - restore_gate.REMEMBERED_FOR_S - 1):
                self.assertIsNone(restore_gate.queue_note(run["id"]))  # long after the start: only real answers
            self.tick(tasks=())  # the task ended while the app was down or since
            self.assertIsNone(restore_gate.queue_note(run["id"]))

    def test_queue_note_ends_with_the_task_it_names(self):
        # The queue does not ask while a restore test runs: a waiting test must not go on naming a task
        # the next tick no longer sees.
        self.mode("active")
        self.tick(tasks=[task("gc", ds_key=DSK, upid="UPID:pbs-a:gc")])
        run = self.queued()
        restore_gate.check(run, plan_for(), now=NOW)
        self.assertIsNotNone(restore_gate.queue_note(run["id"]))
        self.tick(tasks=())  # nothing asks the gate now (a restore test runs): the page reads the tick itself
        self.assertIsNone(restore_gate.queue_note(run["id"]))

    def test_a_note_of_a_task_just_started_ends_with_that_task_too(self):
        # The plan had only just started the verify when the gate answered: the answer has no task id.
        note = {
            "reason": "restore_wait_busy_slow",
            "mode": "active",
            "pbs": DSK[0],
            "store": DSK[1],
            "holder": {"kind": "verify", "ns": "", "group": "vm/200", "started": None, "upid": ""},
        }
        self.tick(tasks=[task("verify", 200, ds_key=DSK, upid="UPID:pbs-a:verify")])
        self.assertFalse(restore_gate._holder_gone(note))  # it runs
        self.tick(tasks=[task("verify", 201, ds_key=DSK, upid="UPID:pbs-a:other")])
        self.assertTrue(restore_gate._holder_gone(note))  # another group's verify is not it
        self.tick(tasks=())
        self.assertTrue(restore_gate._holder_gone(note))
        self.assertFalse(restore_gate._holder_gone({**note, "holder": None}))  # a reason without a task stays

    def test_queue_note_tells_the_last_wait(self):
        self.mode("active")
        self.tick(tasks=self.gc_running())
        run = self.queued()
        self.assertIsNone(restore_gate.queue_note(run["id"]))
        restore_gate.check(run, plan_for(), now=NOW)
        note = restore_gate.queue_note(run["id"])
        holder = note.pop("holder")
        self.assertEqual(note, {"reason": "restore_wait_gc", "mode": "active", "store": STORE, "pbs": HOST})
        self.assertEqual((holder["kind"], holder["group"]), ("gc", ""))  # the running GC it waits for
        self.assertIsNotNone(holder["started"])
