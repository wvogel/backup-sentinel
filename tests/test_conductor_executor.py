"""The conductor's executor against the fake PBS and the database: what it starts, records, settles and
aborts (gated: TRUNCATEs tables)."""

import logging
import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fake_pbs import FakePbs

from app import db
from app.services import notifications
from app.services.api_client import APIError
from app.services.conductor import engine, executor, observer, readiness
from app.services.conductor.model import Action, Datastore, State, Task

HOST = "pbs-frankfurt.example.com"
STORE = "nas-a"
DS = (HOST, STORE)
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
REAL_NOTIFY = notifications.notify_conductor


def setUpModule() -> None:
    db.init_db()


class ExecutorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        observer.reset()
        engine.reset()
        executor.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs,"
                " conductor_decisions, conductor_tasks, conductor_switches, notification_dedup RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        self.conn_id = self.add_connection("pbs-frankfurt")
        self.fake = FakePbs(HOST)
        self.fake.now = NOW
        self.fake.add_datastore(STORE)
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        self.fake.patch(patcher)
        self.notified: list[tuple[str, str, str]] = []
        notify = mock.patch.object(notifications, "notify_conductor", side_effect=self._notify)
        notify.start()
        self.addCleanup(notify.stop)

    def _notify(self, kind: str, subject: str, detail: str = "") -> None:
        self.notified.append((kind, subject, detail))

    def add_connection(self, name: str, cluster_id: int | None = None) -> int:
        cid = cluster_id or self.cid
        db.upsert_pbs_connection(
            cid, {"name": name, "api_url": f"https://{HOST}:8007", "api_token_id": "t", "api_token_secret": "s"}
        )
        return next(c["id"] for c in db.list_pbs_connections(cid) if c["name"] == name)

    # --- what the executor sees ---

    def obs(
        self, *, stopped: bool = False, mismatch: frozenset = frozenset(), extra: tuple = (), **ds
    ) -> observer.Observation:
        """The observation: what the fake runs now (ours = recorded own UPIDs), the datastore active."""
        mine = db.own_upids(NOW - timedelta(days=35))
        tasks = []
        for t in self.fake.tasks:
            if "endtime" in t:
                continue
            kind = {"garbage_collection": "gc", "verify_group": "verify", "verify_snapshot": "verify"}.get(
                t["worker_type"], t["worker_type"]
            )
            group = t["worker_id"].split(":", 1)[1].rsplit("/", 1)[0] if kind == "verify" else ""
            if kind == "verify" and t["worker_type"] == "verify_group":
                group = t["worker_id"].split(":", 1)[1]
            tasks.append(
                Task(kind=kind, ds=DS, ns="", group=group, node="", src=None,
                     started=datetime.fromtimestamp(t["starttime"], UTC), ours=t["upid"] in mine, upid=t["upid"])
            )  # fmt: skip
        datastore = Datastore(key=DS, mode="active", slow=False, gc_interval_days=7, verify_recheck_days=30,
                              last_gc_end=ds.get("last_gc_end", NOW - timedelta(days=1)), known=True)  # fmt: skip
        state = State(now=NOW, datastores=(datastore,), tasks=tuple(tasks) + extra, global_stopped=stopped)
        return observer.Observation(state, verify_est_s={(*DS, "", "vm/100"): 600}, gc_est_s={DS: 1800},
                                    verify_mismatch=mismatch)  # fmt: skip

    def act(self, actions: list[Action], obs: observer.Observation | None = None, now: datetime = NOW) -> None:
        executor.act(actions, obs or self.obs(), now)

    def own(self) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_tasks ORDER BY id")
            return [dict(r) for r in cur.fetchall()]

    def decisions(self) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_decisions ORDER BY id")
            return [dict(r) for r in cur.fetchall()]

    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _d in self.fake.calls if m != "GET"]

    def snapshot(self, backup_id: str = "100", days_ago: int = 1) -> datetime:
        when = NOW - timedelta(days=days_ago)
        self.fake.add_snapshot(STORE, "vm", backup_id, when)
        return when


GC = Action(kind="start_gc", ds=DS, reason="gc_due")


def verify(group: str = "vm/100", snapshots: tuple = (), **kw) -> Action:
    return Action(kind="start_verify", ds=DS, group=group, snapshots=snapshots, reason="verify_due", **kw)


def prune(group: str = "vm/100", keep: dict | None = None) -> Action:
    return Action(kind="prune", ds=DS, group=group, keep=keep or {"keep-last": 1}, reason="prune_due")


class StartTests(ExecutorTestCase):
    def test_start_gc_records_upid_before_returning(self) -> None:
        recorded: list[list[dict]] = []
        real_insert = db.insert_conductor_decisions

        def insert(rows):  # the decision rows come last: the own task is already there
            recorded.append(self.own())
            real_insert(rows)

        with mock.patch.object(executor.db, "insert_conductor_decisions", side_effect=insert):
            self.act([GC])
        (gc,) = [t for t in self.fake.tasks if t["worker_type"] == "garbage_collection"]
        (task,) = recorded[0]
        self.assertEqual((task["kind"], task["upid"], task["pbs_connection_id"]), ("gc", gc["upid"], self.conn_id))
        self.assertIsNone(task["ended_at"])
        (row,) = self.decisions()
        self.assertEqual(
            (row["mode"], row["task_id"], row["upid"], row["kind"]), ("active", task["id"], gc["upid"], "start_gc")
        )
        self.assertEqual((row["virtual_start"], row["virtual_end"]), (NOW, NOW + timedelta(seconds=1800)))
        self.assertFalse(row["ended"])

    def test_a_failed_record_logs_the_upid_and_does_not_start_again(self) -> None:
        with mock.patch.object(executor.db, "record_own_task", side_effect=RuntimeError("db gone")):
            with self.assertLogs(executor.logger, logging.ERROR) as logs:
                self.act([GC])
        (gc,) = self.fake.tasks
        self.assertIn(gc["upid"], "\n".join(logs.output))
        self.assertEqual(self.writes(), [("POST", f"/admin/datastore/{STORE}/gc")])
        (row,) = self.decisions()
        self.assertIsNone(row["task_id"])
        # next tick: the GC runs, foreign-looking; it is neither started again nor aborted
        self.act([GC, Action(kind="abort", ds=DS, upid=gc["upid"])])
        self.assertEqual(self.writes(), [("POST", f"/admin/datastore/{STORE}/gc")])

    def test_verify_with_one_snapshot_passes_backup_time_and_without_verifies_the_group(self) -> None:
        when = self.snapshot()
        self.snapshot("101")
        self.act([verify(snapshots=(when,), ignore_verified=False)])
        self.fake.finish(self.fake.tasks[-1]["upid"])
        self.act([verify("vm/101", ignore_verified=True, outdated_after_days=30, read_threads=1)])
        posts = [(p, d) for m, p, d in self.fake.calls if m == "POST"]
        self.assertEqual(
            posts,
            [
                (f"/admin/datastore/{STORE}/verify",
                 {"backup-type": "vm", "backup-id": "100", "backup-time": str(int(when.timestamp())), "ignore-verified": "0"}),
                (f"/admin/datastore/{STORE}/verify",
                 {"backup-type": "vm", "backup-id": "101", "ignore-verified": "1", "outdated-after": "30",
                  "read-threads": "1"}),
            ],
        )  # fmt: skip
        first, second = self.own()
        self.assertEqual((first["kind"], first["grp"], first["snapshot_time"]), ("verify", "vm/100", when))
        self.assertTrue(first["upid"].split(":")[6] == "verify_snapshot")
        self.assertEqual((second["grp"], second["snapshot_time"]), ("vm/101", None))
        self.assertTrue(second["upid"].split(":")[6] == "verify_group")

    def test_prune_is_recorded_with_its_keep(self) -> None:
        for days in (1, 2, 3):
            self.snapshot(days_ago=days)
        self.act([prune(keep={"keep-last": 2})])
        self.assertEqual(len(self.fake.datastores[STORE]["snapshots"]), 2)
        (task,) = self.own()
        self.assertEqual(
            (task["kind"], task["grp"], task["ok"], task["ended_at"], task["keep"], task["upid"]),
            ("prune", "vm/100", True, NOW, {"keep-last": 2}, ""),
        )
        (row,) = self.decisions()
        self.assertEqual(
            (row["kind"], row["mode"], row["task_id"], row["ended"]), ("prune", "active", task["id"], True)
        )
        self.assertEqual(row["virtual_end"], NOW)

    def test_prunes_are_capped_per_datastore(self) -> None:
        for i in range(25):
            self.snapshot(str(100 + i))
        with self.assertLogs(executor.logger, logging.WARNING):
            self.act([prune(f"vm/{100 + i}") for i in range(25)])
        self.assertEqual(len(self.own()), executor.MAX_PRUNES_PER_DATASTORE)

    def test_one_start_of_each_kind_per_host_per_tick(self) -> None:
        self.fake.add_datastore("nas-b")
        self.snapshot()
        with self.assertLogs(executor.logger, logging.WARNING):
            self.act([GC, Action(kind="start_gc", ds=(HOST, "nas-b")), verify()])
        kinds = sorted(t["worker_type"] for t in self.fake.tasks)
        self.assertEqual(kinds, ["garbage_collection", "verify_group"])

    def test_no_connection_is_a_decision_row_and_nothing_else(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pbs_connections SET api_token_secret = ''")
            conn.commit()
        self.act([GC])
        self.assertEqual((self.fake.calls, self.own()), ([], []))
        (row,) = self.decisions()
        self.assertEqual((row["reason"], row["ended"], row["mode"]), ("no_connection", True, "active"))

    def test_the_lowest_connection_with_a_token_is_used(self) -> None:
        db.create_cluster("pve-hamburg", "pve-hamburg", "https://pve-hamburg.example.de:8006", "secret")
        later = self.add_connection("pbs-frankfurt", db.get_cluster_by_slug("pve-hamburg")["id"])  # same PBS
        self.assertGreater(later, self.conn_id)
        conns = db.list_pbs_connections()
        self.assertEqual(executor.connections_by_host(conns)[HOST]["id"], self.conn_id)
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pbs_connections SET api_token_secret = '' WHERE id = %s", (self.conn_id,))
            conn.commit()
        self.assertEqual(executor.connections_by_host(db.list_pbs_connections())[HOST]["id"], later)


class RefusalTests(ExecutorTestCase):
    def test_a_403_backs_off_and_does_not_stop_other_actions(self) -> None:
        self.snapshot()
        self.fake.deny(f"/admin/datastore/{STORE}/gc", "POST")
        with mock.patch.object(executor.readiness, "reset", wraps=readiness.reset) as reset:
            self.act([GC, verify(), prune()])
        reset.assert_called_once()
        gc, ver, pru = self.own()
        self.assertEqual(
            (gc["kind"], gc["ok"], gc["ended_at"], gc["detail"], gc["upid"]), ("gc", False, NOW, "permission", "")
        )
        self.assertEqual((ver["kind"], ver["ok"]), ("verify", None))
        self.assertEqual((pru["kind"], pru["ok"]), ("prune", True))
        self.assertEqual([n[0] for n in self.notified], ["gc_failed"])
        # the observer backs off from the failed GC (not_before) through this row
        own = [observer._own_row(t) for t in db.list_own_tasks(NOW - timedelta(days=1))]
        gc_rows = [r for r in own if r["kind"] == "gc"]
        self.assertEqual(
            observer.backoff_until((r["started"], r["ended"], r["ok"]) for r in gc_rows), NOW + timedelta(hours=1)
        )

    def test_gc_already_running_is_not_a_failure(self) -> None:
        self.fake.request("POST", f"/api2/json/admin/datastore/{STORE}/gc")  # someone else's, not yet observed
        with mock.patch.object(executor, "fetch_running_tasks", return_value=[]):  # the re-check misses it
            self.act([GC])
        self.assertEqual(self.own(), [])
        (row,) = self.decisions()
        self.assertEqual(row["reason"], "already_running")
        self.assertEqual(self.notified, [])

    def test_maintenance_mode_is_a_failed_task_with_the_short_reason(self) -> None:
        self.fake.datastores[STORE]["maintenance-mode"] = "read-only"
        self.act([GC])
        (task,) = self.own()
        self.assertEqual(task["ok"], False)
        self.assertEqual(task["detail"], f"datastore '{STORE}' is in maintenance mode: read-only")

    def test_no_answer_to_a_start_is_an_open_task_of_unknown_outcome_that_adopts_the_observed_one(self) -> None:
        def lost(*_a, **_kw):  # PBS started the GC, the answer never arrived
            self.fake.request("POST", f"/api2/json/admin/datastore/{STORE}/gc")
            raise APIError("PBS API request failed for POST /api2/json/admin/datastore/nas-a/gc: timed out")

        with mock.patch.object(executor.pbs_write, "start_gc", side_effect=lost):
            self.act([GC])
        (task,) = self.own()
        self.assertEqual(
            (task["upid"], task["detail"], task["ended_at"], task["ok"]), ("", "outcome unknown", None, None)
        )
        (gc,) = self.fake.tasks
        self.act([GC])  # next tick: the GC is observed running → adopted, not started again
        (task,) = self.own()
        self.assertEqual((task["upid"], task["ended_at"]), (gc["upid"], None))
        self.assertEqual(self.writes(), [("POST", f"/admin/datastore/{STORE}/gc")])
        self.fake.finish(gc["upid"])
        self.act([])
        self.assertTrue(self.own()[0]["ok"])

    def test_no_answer_and_no_task_closes_as_failed_after_two_ticks(self) -> None:
        timeout = APIError("PBS API request failed: timed out")
        with mock.patch.object(executor.pbs_write, "start_gc", side_effect=timeout):
            self.act([GC])
        self.act([])
        self.assertIsNone(self.own()[0]["ended_at"])
        self.act([])
        (task,) = self.own()
        self.assertEqual((task["ok"], task["ended_at"]), (False, NOW))
        self.assertTrue(task["detail"].startswith("outcome unknown"))

    def test_no_answer_to_a_prune_is_ended_without_a_result(self) -> None:
        self.snapshot()
        with mock.patch.object(executor.pbs_write, "prune_group", side_effect=APIError("connection reset")):
            self.act([prune()])
        (task,) = self.own()
        self.assertEqual((task["ok"], task["ended_at"], task["detail"]), (None, NOW, "outcome unknown"))

    def test_a_refused_abort_is_logged_at_error_and_nothing_crashes(self) -> None:
        self.snapshot()
        self.act([verify()])
        upid = self.fake.tasks[-1]["upid"]
        with mock.patch.object(executor.pbs_write, "abort_task", side_effect=ValueError("only a verify")):
            with self.assertLogs(executor.logger, logging.ERROR):
                self.act([Action(kind="abort", ds=DS, upid=upid, reason="backup_starts"), prune("vm/100")])
        self.assertEqual(self.own()[0]["detail"], "")  # not noted as aborted


class CrashAndAbortTests(ExecutorTestCase):
    def test_crash_between_post_and_record(self) -> None:
        # The GC was started by Sentinel's own token, then the process died before recording it.
        upid = self.fake.request("POST", f"/api2/json/admin/datastore/{STORE}/gc")
        stale = self.obs(extra=())  # an observation of a minute ago, before the GC
        stale = replace(stale, state=replace(stale.state, tasks=()))
        self.act([GC], stale)  # the re-check on the PBS sees it: no second GC
        self.act([Action(kind="abort", ds=DS, upid=upid)])  # foreign-looking: never aborted
        self.assertEqual(self.writes(), [("POST", f"/admin/datastore/{STORE}/gc")])
        self.assertEqual(self.own(), [])
        self.assertEqual([r["reason"] for r in self.decisions()], ["already_running"])
        self.assertNotIn("endtime", self.fake.tasks[0])

    def test_abort_only_own_non_gc_tasks(self) -> None:
        self.snapshot()
        self.snapshot("101")
        self.act([GC, verify()])
        gc_upid = next(t["upid"] for t in self.fake.tasks if t["worker_type"] == "garbage_collection")
        mine = next(t["upid"] for t in self.fake.tasks if t["worker_type"] == "verify_group")
        foreign = self.fake.request("POST", f"/api2/json/admin/datastore/{STORE}/verify",
                                    {"backup-type": "vm", "backup-id": "101"})  # fmt: skip
        self.act([Action(kind="abort", ds=DS, upid=u, reason="backup_starts") for u in (gc_upid, foreign, mine)])
        deletes = [p for m, p in self.writes() if m == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertIn("verify_group", self.fake._task(mine)["worker_type"])
        self.assertIn("endtime", self.fake._task(mine))
        self.assertNotIn("endtime", self.fake._task(gc_upid))
        self.assertNotIn("endtime", self.fake._task(foreign))
        own_verify = next(t for t in self.own() if t["upid"] == mine)
        self.assertEqual(own_verify["detail"], "aborted: backup_starts")
        # settled next tick: aborted, no result (no back-off as a failure)
        self.act([])
        own_verify = next(t for t in self.own() if t["upid"] == mine)
        self.assertIsNone(own_verify["ok"])
        self.assertIsNotNone(own_verify["ended_at"])
        self.assertTrue(own_verify["detail"].startswith("aborted: backup_starts"))
        self.assertEqual(self.notified, [])  # an aborted verify is no corrupt snapshot

    def test_abort_goes_through_the_connection_that_started_the_task(self) -> None:
        self.snapshot()
        self.act([verify()])
        upid = self.fake.tasks[-1]["upid"]
        with db.connect() as conn, conn.cursor() as cur:  # a newer registration of the same PBS, lower id now
            cur.execute("UPDATE conductor_tasks SET pbs_connection_id = 999")
            conn.commit()
        self.act([Action(kind="abort", ds=DS, upid=upid)])
        self.assertEqual([m for m, _p in self.writes()], ["POST"])  # gone: not aborted
        (task,) = self.own()
        self.assertIsNone(task["ok"])
        self.assertTrue(task["detail"].startswith("lost:"))
        self.assertTrue(observer.lost_task(task))

    def test_global_stop_aborts_own_verify_but_not_gc(self) -> None:
        self.snapshot()
        self.act([GC, verify()])
        stopped = self.obs(stopped=True)
        self.act([], stopped)
        self.act([], self.obs(stopped=True))  # once per stop: no second abort
        deletes = [p for m, p in self.writes() if m == "DELETE"]
        self.assertEqual(len(deletes), 1)
        gc, ver = self.own()
        self.assertIsNone(gc["ended_at"])
        self.assertTrue(ver["detail"].startswith("aborted on stop"))
        self.assertIsNotNone(ver["ended_at"])  # settled on the second tick
        self.assertNotIn("endtime", next(t for t in self.fake.tasks if t["worker_type"] == "garbage_collection"))
        rows = [r for r in self.decisions() if r["kind"] == "abort"]
        self.assertEqual([(r["reason"], r["task_id"]) for r in rows], [("global_stop", ver["id"])])


class SettleTests(ExecutorTestCase):
    def test_settle_closes_finished_tasks_with_their_result(self) -> None:
        self.snapshot()
        self.snapshot("101")
        self.act([GC, verify()])
        self.fake.add_datastore("nas-b")
        self.fake.advance(minutes=20)
        gc_upid = next(t["upid"] for t in self.fake.tasks if t["worker_type"] == "garbage_collection")
        ver_upid = next(t["upid"] for t in self.fake.tasks if t["worker_type"] == "verify_group")
        self.fake.finish(gc_upid, ok=False, status="TASK ERROR: out of space")
        self.fake.finish(ver_upid, ok=False, status="verification failed - please check the log")
        self.act([])
        gc, ver = self.own()
        self.assertEqual((gc["ok"], gc["detail"], gc["ended_at"]), (False, "TASK ERROR: out of space", self.fake.now))
        self.assertEqual((ver["ok"], ver["detail"]), (False, "verification failed - please check the log"))
        self.assertEqual(
            self.notified,
            [
                ("gc_failed", f"{HOST}/{STORE}", "TASK ERROR: out of space"),
                ("verify_corrupt", f"{HOST}/{STORE}/vm/100", "verification failed - please check the log"),
            ],
        )
        # an OK end
        self.act([verify("vm/101")])
        upid = self.fake.tasks[-1]["upid"]
        self.fake.finish(upid)
        self.act([])
        self.assertEqual(self.own()[-1]["ok"], True)

    def test_a_running_task_stays_open_and_an_unreadable_status_is_retried_then_lost(self) -> None:
        self.act([GC])
        upid = self.fake.tasks[0]["upid"]
        self.act([])  # observed running: open, no status asked
        self.assertFalse(any(p.endswith("/status") for _m, p, _d in self.fake.calls))
        self.fake.finish(upid)
        self.fake.deny("/nodes/localhost/tasks", "GET")
        unobserved = replace(self.obs(), state=replace(self.obs().state, tasks=()))
        self.act([], unobserved)
        self.act([], unobserved, NOW + timedelta(hours=23))
        self.assertIsNone(self.own()[0]["ended_at"])
        self.act([], unobserved, NOW + timedelta(hours=24))
        (task,) = self.own()
        self.assertIsNone(task["ok"])
        self.assertTrue(task["detail"].startswith("lost: status unreadable"))

    def test_notifications_for_mismatch_and_overdue_gc(self) -> None:
        key = (*DS, "", "vm/100")
        self.act([], self.obs(mismatch=frozenset({key}), last_gc_end=NOW - timedelta(days=15)))
        self.assertEqual(
            [(k, s) for k, s, _d in self.notified],
            [("provenance_mismatch", f"{HOST}/{STORE}/vm/100"), ("gc_overdue", f"{HOST}/{STORE}")],
        )
        self.notified.clear()
        self.act([], self.obs(last_gc_end=NOW - timedelta(days=13)))  # 13 < 2 x 7 days
        self.assertEqual(self.notified, [])


class NotifyConductorTests(ExecutorTestCase):
    def test_notify_conductor_is_deduplicated_and_translated(self) -> None:
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            REAL_NOTIFY("gc_failed", f"{HOST}/{STORE}", "TASK ERROR: x")
            REAL_NOTIFY("gc_failed", f"{HOST}/{STORE}", "TASK ERROR: x")
        self.assertEqual(len(sent), 1)
        self.assertIn(f"{HOST}/{STORE}", sent[0]["title"])
        self.assertTrue(sent[0]["message"].endswith("TASK ERROR: x"))
        self.assertEqual(sent[0]["notification_type"], "conductor_gc_failed")
        with self.assertRaises(ValueError):
            REAL_NOTIFY("nonsense", "x")

    def test_texts_exist_in_both_languages(self) -> None:
        from app.i18n import tl

        for lang in ("de", "en"):
            for kind in notifications.CONDUCTOR_KINDS:
                for part in ("title", "message"):
                    key = f"notify.conductor_{kind}_{part}"
                    self.assertNotEqual(tl(lang, key, subject="s"), key, (lang, key))


class EndToEndTests(ExecutorTestCase):
    """Three ticks of the real engine (real observer, real planner, the executor) on the fake PBS."""

    def setUp(self) -> None:
        super().setUp()
        db.set_conductor_datastore(*DS, mode="active")  # directly in the DB (the switch comes later)
        self.fake.datastores[STORE]["gc"] = {
            "last-run-endtime": int((NOW - timedelta(days=6, hours=23, minutes=58)).timestamp()),
            "last-run-state": "OK",
        }
        for backup_id in ("100", "101"):
            for days in range(5, 0, -1):
                self.fake.add_snapshot(STORE, "vm", backup_id, NOW - timedelta(days=days, hours=-1))
        patches = [  # no cluster is conducted: nothing on PVE is asked
            mock.patch.object(observer, "running_backups", return_value=({}, set())),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def sync_listing(self) -> None:
        """The hourly snapshot sync: the fake's listing into the database."""
        rows = [
            {
                "backup_type": s["backup-type"],
                "backup_id": s["backup-id"],
                "backup_time": s["backup-time"],
                "verify_state": (s.get("verification") or {}).get("state"),
                "verify_upid": (s.get("verification") or {}).get("upid"),
                "encrypted": False,
            }
            for s in self.fake.datastores[STORE]["snapshots"]
        ]
        db.replace_pbs_snapshots(self.conn_id, {(STORE, ""): rows})
        observer.invalidate()

    def tick(self, now: datetime) -> None:
        self.fake.now = now
        self.sync_listing()
        engine.tick(now, act=executor.act)

    def new(self, seen: int) -> list[tuple[str, str]]:
        return [(t["kind"], t["grp"]) for t in self.own()[seen:]]

    def test_a_night_of_three_ticks(self) -> None:
        # tick 1: one verify (heavy) and the prune of the other freshly backed-up group; the GC, nearly due,
        # waits while the verify runs
        self.tick(NOW)
        self.assertEqual(self.new(0), [("verify", "vm/100"), ("prune", "vm/101")])
        verify_upid = self.own()[0]["upid"]
        # ticks 2 and 3 (the GC is due by now): the verify runs → no second verify, no GC, nothing twice
        self.tick(NOW + timedelta(minutes=1))
        self.tick(NOW + timedelta(minutes=2))
        self.assertEqual(len(self.own()), 2)
        self.fake.advance(minutes=8)
        self.fake.finish(verify_upid)
        # the verify ended: settled OK, its group pruned now; the GC still waits for that prune
        self.tick(NOW + timedelta(minutes=10))
        self.assertTrue(self.own()[0]["ok"])
        self.assertEqual(self.new(2), [("prune", "vm/100")])
        # nothing heavy runs and no prune is due: the GC, and no verify next to it
        self.tick(NOW + timedelta(minutes=11))
        self.assertEqual(self.new(3), [("gc", "")])
        gc_upid = self.own()[3]["upid"]
        self.tick(NOW + timedelta(minutes=12))
        self.assertEqual(self.new(4), [])
        self.fake.advance(minutes=30)
        self.fake.finish(gc_upid)
        # the GC ended: settled, then the next group's verify
        self.tick(NOW + timedelta(minutes=45))
        self.assertTrue(self.own()[3]["ok"])
        self.assertEqual(self.new(4), [("verify", "vm/101")])
        starts = [p for m, p in self.writes() if m == "POST"]
        self.assertEqual(
            starts,
            [f"/admin/datastore/{STORE}/{k}" for k in ("verify", "prune", "prune", "gc", "verify")],
        )
        self.assertFalse(any(m == "DELETE" for m, _p in self.writes()))  # nothing aborted
        rows = self.decisions()
        self.assertEqual({r["mode"] for r in rows}, {"active"})
        self.assertEqual([r["task_id"] for r in rows], [t["id"] for t in self.own()])
