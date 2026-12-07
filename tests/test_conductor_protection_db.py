"""Protection follows the source (task 10b) against the database and the fake PBS: migration 28, the
listing, the observer's overlay, the executor and three engines ticks end to end (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fake_pbs import FakePbs

from app import db
from app.services import notifications, pbs
from app.services.api_client import APIError
from app.services.conductor import engine, executor, observer, pbs_write, readiness
from app.services.conductor.model import Action, Copy, Datastore, Guest, Snap, State
from app.services.conductor.settings import GuestPlan

SRC_HOST = "pbs-frankfurt.example.com"
OFF_HOST = "pbs-hamburg.example.com"
SRC_STORE, OFF_STORE = "nas-a", "vault-b"
OFF_DS = (OFF_HOST, OFF_STORE)
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
T1 = NOW - timedelta(days=3)
T2 = NOW - timedelta(days=2)
AUTHID = "sentinel@pbs!conductor"
REAL_NOTIFY = notifications.notify_conductor
COPY = (OFF_HOST, OFF_STORE, "", "vm/100")


def setUpModule() -> None:
    db.init_db()


def _truncate() -> None:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "TRUNCATE clusters, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs,"
            " conductor_cluster, conductor_decisions, conductor_tasks, conductor_switches, notification_dedup"
            " RESTART IDENTITY CASCADE"
        )
        conn.commit()


def protect(when: datetime = T1, kind: str = "protect") -> Action:
    reason = "source_protected" if kind == "protect" else "source_unprotected"
    return Action(kind=kind, ds=OFF_DS, group="vm/100", snapshots=(when,), reason=reason, src=(SRC_HOST, SRC_STORE))


class Base(unittest.TestCase):
    def setUp(self) -> None:
        observer.reset()
        engine.reset()
        executor.reset()
        _truncate()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        self.src_id = self.add_connection("pbs-frankfurt", SRC_HOST)
        self.off_id = self.add_connection("pbs-hamburg", OFF_HOST)
        self.src = FakePbs(SRC_HOST)
        self.off = FakePbs(OFF_HOST)
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        for fake in (self.src, self.off):
            fake.now = NOW
            fake.patch(patcher)
        self.src.add_datastore(SRC_STORE)
        self.off.add_datastore(OFF_STORE)
        self.notified: list[tuple[str, str, str]] = []
        notify = mock.patch.object(notifications, "notify_conductor", side_effect=self._notify)
        notify.start()
        self.addCleanup(notify.stop)

    def _notify(self, kind: str, subject: str, detail: str = "", **params) -> None:
        params.pop("guest", None)  # (the name beside the group: tests/test_guest_names.py)
        self.notified.append((kind, subject, detail, params))

    def add_connection(self, name: str, host: str) -> int:
        db.upsert_pbs_connection(
            self.cid, {"name": name, "api_url": f"https://{host}:8007", "api_token_id": AUTHID, "api_token_secret": "s"}
        )
        return next(c["id"] for c in db.list_pbs_connections(self.cid) if c["name"] == name)

    def own(self) -> list[dict]:
        """Own protect/unprotect tasks (an active datastore also verifies and prunes)."""
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_tasks WHERE kind IN ('protect', 'unprotect') ORDER BY id")
            return [dict(r) for r in cur.fetchall()]

    def decisions(self) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM conductor_decisions ORDER BY id")
            return [dict(r) for r in cur.fetchall()]

    def puts(self) -> list[dict]:
        """The protect/unprotect calls on the offsite PBS (the source's are the test's own, a human's)."""
        return [d for m, p, d in self.off.calls if m == "PUT" and p.endswith("/protected")]

    def copy_flag(self, when: datetime = T1) -> bool:
        (snap,) = [s for s in self.off.datastores[OFF_STORE]["snapshots"] if s["backup-time"] == int(when.timestamp())]
        return snap["protected"]


class MigrationTests(Base):
    def test_migration_28_is_additive_and_idempotent(self) -> None:
        from app import db_core, db_migrations

        def fresh_pool() -> None:  # the pooled connections cached plans of the tables as they were
            if db_core._pool is not None:
                db_core._pool.close()
            db_core._pool = None

        self.addCleanup(fresh_pool)
        self.addCleanup(db_migrations.run_migrations)
        db.replace_pbs_snapshots(self.src_id, {(SRC_STORE, ""): [{"backup_type": "vm", "backup_id": "100",
                                                                   "backup_time": 1000, "protected": True}]})  # fmt: skip
        with db.connect() as conn, conn.cursor() as cur:  # the schema before 28
            cur.execute("ALTER TABLE pbs_snapshots DROP COLUMN protected")
            cur.execute("ALTER TABLE conductor_decisions DROP COLUMN snapshot_time")
            cur.execute("ALTER TABLE conductor_decisions DROP COLUMN src_ns")
            for column in ("src_host", "src_store", "src_ns"):
                cur.execute(f"ALTER TABLE conductor_tasks DROP COLUMN {column}")
            cur.execute("ALTER TABLE notification_dedup DROP COLUMN expires_at")
            cur.execute("INSERT INTO notification_dedup (dedup_key, sent_at) VALUES ('old', now() - interval '1 day')")
            cur.execute("DELETE FROM schema_migrations WHERE version = 28")
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [28])
        (statements,) = [s for v, _d, s in db_migrations.MIGRATIONS if v == 28]
        with db.connect() as conn, conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
            conn.commit()
        self.assertEqual(db_migrations.run_migrations(), [])
        (row,) = db.list_pbs_snapshots([self.src_id])
        self.assertIsNone(row["protected"])  # stored before the column existed: unknown
        # A key stored before keeps the 24 h every key had then (v3.41.2), counted from its sending: an alert
        # sent a day ago may be sent again now, not muted for weeks after the upgrade.
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT expires_at - sent_at AS kept FROM notification_dedup WHERE dedup_key = 'old'")
            self.assertEqual(cur.fetchone()["kept"], timedelta(days=1))
        from app.db_notifications import try_claim_dedup

        self.assertTrue(try_claim_dedup("old", 86400))
        # a claim made since with a longer life is left as it is by a rerun of the migration
        self.assertTrue(try_claim_dedup("month", 30 * 86400))
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT expires_at FROM notification_dedup WHERE dedup_key = 'month'")
            before = cur.fetchone()["expires_at"]
            for statement in statements:
                cur.execute(statement)
            conn.commit()
            cur.execute("SELECT expires_at FROM notification_dedup WHERE dedup_key = 'month'")
            self.assertEqual(cur.fetchone()["expires_at"], before)
        db.replace_pbs_snapshots(self.src_id, {(SRC_STORE, ""): [{"backup_type": "vm", "backup_id": "100",
                                                                   "backup_time": 1000, "protected": False}]})  # fmt: skip
        (row,) = db.list_pbs_snapshots([self.src_id])
        self.assertIs(row["protected"], False)

    def test_the_listing_carries_the_flag(self) -> None:
        rows = pbs._guest_snapshots(
            [
                {"backup-type": "vm", "backup-id": "100", "backup-time": 1000, "size": 1, "protected": True},
                {"backup-type": "vm", "backup-id": "100", "backup-time": 2000, "size": 1, "protected": False},
                {"backup-type": "vm", "backup-id": "100", "backup-time": 3000, "size": 1},  # PBS's default: false
            ]
        )
        self.assertEqual([r["protected"] for r in rows], [True, False, False])

    def test_own_protections_are_the_latest_successful_per_snapshot_however_old_with_their_source(self) -> None:
        def record(kind: str, when: datetime, ok: bool | None, at: datetime, src: str = SRC_STORE) -> None:
            db.record_own_task(pbs_host=OFF_HOST, store=OFF_STORE, grp="vm/100", kind=kind, started_at=at,
                               ended_at=at, ok=ok, snapshot_time=when, src_host=SRC_HOST, src_store=src)  # fmt: skip

        old = NOW - timedelta(days=400)
        t3, t4 = NOW - timedelta(days=1), NOW - timedelta(hours=5)
        record("protect", T1, True, old)  # years ago: still Backup Sentinel's
        record("protect", T2, True, old)
        record("unprotect", T2, True, NOW - timedelta(days=1))  # taken back
        record("unprotect", T1, None, NOW)  # outcome unknown: still Backup Sentinel's
        record("protect", t3, False, NOW)  # refused: not Backup Sentinel's
        record("protect", t4, None, NOW, src="other")  # unknown outcome, never succeeded
        own, unknown = observer._own_protected()
        self.assertEqual(own, {(COPY, T1): (SRC_HOST, SRC_STORE, "")})
        self.assertEqual(unknown, frozenset({(COPY, t4)}))


class OverlayTests(unittest.TestCase):
    """An own protect/unprotect the stored listing cannot show yet (pure)."""

    def own(self, kind: str, ok: bool | None, ended: datetime, row_id: int = 1) -> dict:
        return {"id": row_id, "kind": kind, "host": OFF_HOST, "store": OFF_STORE, "ns": "", "group": "vm/100",
                "upid": "", "started": ended, "ended": ended, "ok": ok, "snapshot_time": T1}  # fmt: skip

    def flag(self, own: list[dict], listed: datetime, listed_flag: bool | None = False) -> bool | None:
        snaps = {COPY: (Snap(T1, T1, None, True, protected=listed_flag),)}
        return observer._apply_own_protections(snaps, own, {OFF_HOST: listed})[COPY][0].protected

    def test_a_successful_protect_after_the_listing_counts_until_the_next_listing(self) -> None:
        self.assertIs(self.flag([self.own("protect", True, NOW)], NOW - timedelta(minutes=30)), True)
        self.assertIs(self.flag([self.own("protect", True, NOW)], NOW + timedelta(minutes=30)), False)  # it decides
        self.assertIs(self.flag([self.own("unprotect", True, NOW)], NOW - timedelta(minutes=1), True), False)

    def test_a_refused_or_unknown_one_makes_the_flag_unknown_until_the_next_listing(self) -> None:
        for ok in (None, False):
            self.assertIsNone(self.flag([self.own("protect", ok, NOW)], NOW - timedelta(minutes=30)), ok)
            self.assertIs(self.flag([self.own("protect", ok, NOW)], NOW + timedelta(minutes=30)), False, ok)

    def test_the_latest_own_task_wins_and_other_kinds_are_ignored(self) -> None:
        rows = [self.own("protect", True, NOW, 1), self.own("unprotect", True, NOW, 2)]
        self.assertIs(self.flag(rows, NOW - timedelta(hours=1), True), False)
        prune = {**self.own("protect", True, NOW), "kind": "prune"}
        self.assertIs(self.flag([prune], NOW - timedelta(hours=1)), False)


class ExecutorTests(Base):
    def setUp(self) -> None:
        super().setUp()
        db.set_conductor_datastore(*OFF_DS, mode="active")  # the executor re-reads the switch before each write

    def obs(self, mode: str = "active") -> observer.Observation:
        datastore = Datastore(key=OFF_DS, mode=mode, slow=False, gc_interval_days=7, verify_recheck_days=30,
                              last_gc_end=NOW - timedelta(days=1), known=True)  # fmt: skip
        return observer.Observation(State(now=NOW, datastores=(datastore,)), verify_est_s={}, gc_est_s={})

    def copy(self, when: datetime = T1, protected: bool = False) -> None:
        self.off.add_snapshot(OFF_STORE, "vm", "100", when, protected=protected)

    def test_a_protect_is_one_put_recorded_with_its_snapshot_and_source(self) -> None:
        self.copy()
        self.src.add_snapshot(SRC_STORE, "vm", "100", T1, protected=False)
        executor.act([protect()], self.obs(), NOW)
        (put,) = self.puts()
        self.assertEqual((put["backup-time"], put["protected"]), (str(int(T1.timestamp())), "1"))
        self.assertTrue(self.copy_flag())
        (task,) = self.own()
        self.assertEqual((task["kind"], task["snapshot_time"], task["ok"], task["ended_at"], task["upid"]),
                         ("protect", T1, True, NOW, ""))  # fmt: skip
        self.assertEqual((task["src_host"], task["src_store"], task["src_ns"]), (SRC_HOST, SRC_STORE, ""))
        (row,) = self.decisions()
        self.assertEqual((row["kind"], row["mode"], row["snapshot_time"], row["task_id"], row["reason"]),
                         ("protect", "active", T1, task["id"], "source_protected"))  # fmt: skip
        self.assertEqual(row["virtual_end"], row["virtual_start"])  # instantaneous
        executor.act([protect(kind="unprotect")], self.obs(), NOW + timedelta(minutes=1))
        self.assertFalse(self.copy_flag())
        self.assertEqual([t["kind"] for t in self.own()], ["protect", "unprotect"])

    def test_no_running_task_holds_it_and_no_task_status_is_asked(self) -> None:
        self.copy()
        self.off.request("POST", f"/api2/json/admin/datastore/{OFF_STORE}/gc")  # a GC runs
        before = len(self.off.calls)
        executor.act([protect()], self.obs(), NOW)
        self.assertEqual([m for m, _p, _d in self.off.calls[before:]], ["GET", "PUT"])  # the live flag, the write

    def test_a_copy_protected_already_is_left_alone_and_not_recorded(self) -> None:
        self.copy(protected=True)  # a human protected it since the listing
        executor.act([protect()], self.obs(), NOW)
        self.assertEqual(self.puts(), [])
        self.assertEqual(self.own(), [])
        self.assertEqual([r["reason"] for r in self.decisions()], ["already_protected"])

    def test_an_unprotect_needs_a_live_false_at_the_source(self) -> None:
        self.copy(protected=True)
        self.src.add_snapshot(SRC_STORE, "vm", "100", T1, protected=True)  # protected again at the source
        executor.act([protect(kind="unprotect")], self.obs(), NOW)
        self.assertEqual((self.puts(), self.own()), ([], []))
        self.src.deny(f"/admin/datastore/{SRC_STORE}/protected", "GET")  # unreadable: nothing either
        # (after the 15 minutes a "still protected" hold is remembered: the source is asked again)
        executor.act([protect(kind="unprotect")], self.obs(), NOW + timedelta(minutes=16))
        self.assertEqual((self.puts(), self.own()), ([], []))
        self.assertEqual([r["reason"] for r in self.decisions()], ["source_still_protected", "recheck_failed"])
        self.assertTrue(self.copy_flag())

    def test_a_403_holds_protect_and_unprotect_on_that_datastore_for_an_hour(self) -> None:
        self.copy()
        self.copy(T2, protected=True)
        self.off.deny(f"/admin/datastore/{OFF_STORE}/protected", "PUT")
        with mock.patch.object(executor.readiness, "reset") as reset:
            executor.act([protect()], self.obs(), NOW)
            executor.act([protect(), protect(T2, "unprotect")], self.obs(), NOW + timedelta(minutes=59))
            self.assertEqual(reset.call_count, 1)
        self.assertEqual(len(self.puts()), 1)
        (task,) = self.own()
        self.assertEqual((task["kind"], task["ok"], task["detail"]), ("protect", False, "permission"))
        self.assertEqual([r["reason"] for r in self.decisions()][1:], ["permission_hold", "permission_hold"])

    def test_no_answer_is_ended_without_a_result(self) -> None:
        self.copy()
        with mock.patch.object(executor.pbs_write, "set_protected", side_effect=APIError("timed out")):
            executor.act([protect()], self.obs(), NOW)
        (task,) = self.own()
        self.assertEqual((task["ok"], task["detail"], task["ended_at"], task["snapshot_time"]),
                         (None, "outcome unknown", NOW, T1))  # fmt: skip
        self.assertEqual(self.decisions()[0]["reason"], "outcome_unknown")

    def test_a_snapshot_gone_meanwhile_is_nothing(self) -> None:
        executor.act([protect()], self.obs(), NOW)  # no copy on the PBS (pruned since the listing)
        self.assertEqual((self.puts(), self.own()), ([], []))
        self.assertEqual([r["reason"] for r in self.decisions()], ["recheck_failed"])

    def test_at_most_twenty_per_datastore_per_tick(self) -> None:
        times = [T1 + timedelta(hours=i) for i in range(21)]
        for when in times:
            self.copy(when)
        executor.act([protect(when) for when in times], self.obs(), NOW)
        self.assertEqual(len(self.puts()), 20)
        self.assertEqual(self.decisions()[-1]["reason"], "guard_protect_limit")

    def test_only_the_executor_calls_the_writer(self) -> None:
        self.assertTrue(callable(pbs_write.set_protected))  # the read-only scan allow-lists pbs_write only

    # --- pre-final wave ---

    def live_gets(self, fake: FakePbs) -> int:
        return sum(1 for m, p, _d in fake.calls if m == "GET" and p.endswith("/protected"))

    def test_an_already_protected_hold_asks_the_live_flag_again_only_after_15_minutes(self) -> None:
        self.copy(protected=True)
        for minutes in (0, 1, 10, 14):
            executor.act([protect()], self.obs(), NOW + timedelta(minutes=minutes))
        self.assertEqual(self.live_gets(self.off), 1)
        executor.act([protect()], self.obs(), NOW + timedelta(minutes=16))
        self.assertEqual(self.live_gets(self.off), 2)
        self.assertEqual(self.puts(), [])
        self.assertEqual([r["reason"] for r in self.decisions()], ["already_protected"])  # one row per hold

    def test_a_source_still_protected_hold_asks_the_source_again_only_after_15_minutes(self) -> None:
        self.copy(protected=True)
        self.src.add_snapshot(SRC_STORE, "vm", "100", T1, protected=True)
        for minutes in (0, 5, 14):
            executor.act([protect(kind="unprotect")], self.obs(), NOW + timedelta(minutes=minutes))
        self.assertEqual(self.live_gets(self.src), 1)
        self.src.datastores[SRC_STORE]["snapshots"][0]["protected"] = False  # taken back at the source
        executor.act([protect(kind="unprotect")], self.obs(), NOW + timedelta(minutes=10))
        self.assertTrue(self.copy_flag())  # still inside the 15 minutes: not asked, nothing done
        executor.act([protect(kind="unprotect")], self.obs(), NOW + timedelta(minutes=16))
        self.assertEqual(self.live_gets(self.src), 2)
        self.assertFalse(self.copy_flag())

    def test_the_remembered_hold_is_per_snapshot(self) -> None:
        self.copy(protected=True)
        self.copy(T2)
        executor.act([protect()], self.obs(), NOW)
        executor.act([protect(T2)], self.obs(), NOW + timedelta(minutes=1))  # another snapshot: asked
        self.assertEqual(self.live_gets(self.off), 2)
        self.assertTrue(self.copy_flag(T2))

    def test_an_unprotect_whose_source_pbs_has_no_connection_sends_nothing(self) -> None:
        self.copy(protected=True)
        action = Action(kind="unprotect", ds=OFF_DS, group="vm/100", snapshots=(T1,), reason="source_unprotected",
                        src=("pbs-unknown.example.com", SRC_STORE))  # fmt: skip
        executor.act([action], self.obs(), NOW)
        self.assertEqual([m for m, _p, _d in self.off.calls if m != "GET"], [])
        self.assertEqual((self.src.calls, self.own()), ([], []))
        self.assertEqual([r["reason"] for r in self.decisions()], ["no_connection"])
        self.assertTrue(self.copy_flag())


class NotificationTests(Base):
    def guest(self) -> Guest:
        plan = GuestPlan(True, "pbs-a", "daily", 1, "", None, None)
        return Guest(cluster_id=self.cid, vmid=100, group="vm/100", node="pve1", plan=plan,
                     target=(SRC_HOST, SRC_STORE, "", "vm/100"), offsite=COPY, route_id=1, est_incremental_s=0,
                     est_full_s=0, bitmap_intact=True, attempts=0, needs_attention=False)  # fmt: skip

    def state(self, mode: str) -> State:
        stores = (
            Datastore((SRC_HOST, SRC_STORE), "off", False, 7, 30, NOW - timedelta(days=1), True),
            Datastore(OFF_DS, mode, False, 7, 30, NOW - timedelta(days=1), True),
        )
        older = T1 - timedelta(days=1)
        source = (Snap(older, older, None, True, protected=True), Snap(T1, T1, None, True, protected=True))
        snaps = {self.guest().target: source, COPY: ()}
        copies = (Copy(self.cid, 100, self.guest().target, COPY),)
        return State(now=NOW, guests=(), datastores=stores, snaps=snaps, last_sync={COPY: T2}, copies=copies)

    def test_one_per_group_with_count_and_newest_where_the_offsite_datastore_is_active(self) -> None:
        executor._notify_state(observer.Observation(self.state("dry_run"), {}, {}), NOW)
        self.assertEqual(self.notified, [])  # dry run: the readiness box notes it
        executor._notify_state(observer.Observation(self.state("active"), {}, {}), NOW)
        self.assertEqual(
            self.notified,
            [("protected_no_copy", f"{SRC_HOST}/{SRC_STORE}/vm/100", "2026-11-26 12:00 UTC", {"count": 2})],
        )

    def test_the_alert_is_sent_once_for_good(self) -> None:
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            REAL_NOTIFY("protected_no_copy", "pbs/store/vm/100", "2026-11-26 12:00 UTC", count=2)
            with db.connect() as conn, conn.cursor() as cur:  # a year later, after another alert's clean-up
                cur.execute("UPDATE notification_dedup SET sent_at = now() - interval '400 days'")
                conn.commit()
            REAL_NOTIFY("gc_failed", "pbs/store", "x")
            REAL_NOTIFY("protected_no_copy", "pbs/store/vm/100", "2026-11-26 12:00 UTC", count=3)
            REAL_NOTIFY("protected_no_copy", "pbs/store/vm/100", "2026-11-27 12:00 UTC", count=3)  # a newer one
        self.assertEqual([s["notification_type"] for s in sent],
                         ["conductor_protected_no_copy", "conductor_gc_failed", "conductor_protected_no_copy"])  # fmt: skip
        self.assertIn("2 ", sent[0]["message"])
        self.assertIn("NICHT", sent[0]["message"])  # Backup Sentinel does not fetch them

    def test_a_claim_lasts_its_own_ttl_whatever_other_claims_clean_up(self) -> None:
        from app.db_notifications import try_claim_dedup

        self.assertTrue(try_claim_dedup("month", 30 * 86400))
        self.assertTrue(try_claim_dedup("forever", None))
        self.assertTrue(try_claim_dedup("day", 86400))
        with db.connect() as conn, conn.cursor() as cur:  # 8 days later
            cur.execute("UPDATE notification_dedup SET sent_at = sent_at - interval '8 days',"
                        " expires_at = expires_at - interval '8 days'")  # fmt: skip
            conn.commit()
        self.assertTrue(try_claim_dedup("other", 86400))  # an ordinary claim, and its clean-up
        self.assertFalse(try_claim_dedup("month", 30 * 86400))  # 8 days old, 30 days long: still claimed
        self.assertFalse(try_claim_dedup("forever", None))
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT dedup_key FROM notification_dedup ORDER BY dedup_key")
            self.assertEqual([r["dedup_key"] for r in cur.fetchall()], ["forever", "month", "other"])  # "day" expired
        self.assertTrue(try_claim_dedup("day", 86400))  # claimed again

    def test_texts_exist_in_both_languages(self) -> None:
        from app.i18n import tl

        keys = [
            "notify.conductor_protected_no_copy_title",
            "notify.conductor_protected_no_copy_message",
            "notifications.type_conductor_protected_no_copy",
            "conductor.rt_kind_protect",
            "conductor.rt_kind_unprotect",
            "conductor.reason.source_protected",
            "conductor.reason.source_unprotected",
            "conductor.reason.guard_protect_limit",
            "conductor.rt_snapshot",
            "readiness.kind_protected_copy",
            "readiness.protected_copy_row",
            "readiness.protected_copy_detail",
            "readiness.protected_copy_ambiguous",
            "readiness.protected_copy_ambiguous_detail",
            "readiness.protected_copy_unknown",
            "readiness.protected_copy_unknown_detail",
            "conductor.reason.already_protected",
            "conductor.reason.source_still_protected",
        ]
        for lang in ("de", "en"):
            for key in keys:
                self.assertNotEqual(
                    tl(lang, key, subject="s", guest="g", time="t", count=2, group="g"), key, (lang, key)
                )
        self.assertEqual(tl("de", "conductor.rt_kind_protect"), "Schutz setzen")
        self.assertEqual(tl("de", "conductor.rt_kind_unprotect"), "Schutz aufheben")


class EndToEndTests(Base):
    """Real engine ticks (observer, planner, dry run, executor) on two fake PBS: a guest backs up to the
    Frankfurt PBS, a route copies it to Hamburg, whose datastore's switch decides."""

    def setUp(self) -> None:
        super().setUp()
        db.sync_cluster_inventory(
            self.cid,
            [{"name": "pve1", "status": "online"}],
            [{"node_name": "pve1", "vmid": 100, "name": "vm100", "backup_kind": "daily", "last_backup_at": None}],
        )
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": SRC_HOST, "fingerprint": "", "datastore": SRC_STORE, "namespace": "",
              "pbs_id": self.src_id}],
        )  # fmt: skip
        rid = db.upsert_conductor_route(src_host=SRC_HOST, src_store=SRC_STORE, src_ns="", dst_host=OFF_HOST,
                                        dst_store=OFF_STORE, dst_ns="", remote_name="frankfurt")  # fmt: skip
        # The cluster is in dry run (its guests are observed, nothing is backed up); it is not registered,
        # so nothing on PVE is asked.
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a", default_offsite_route=rid)
        for days in (3, 2):
            when = NOW - timedelta(days=days)
            self.src.add_snapshot(SRC_STORE, "vm", "100", when, protected=days == 3)
            self.off.pull_from(self.src, SRC_STORE, OFF_STORE, "vm", "100", when)
        for fake, store in ((self.src, SRC_STORE), (self.off, OFF_STORE)):
            fake.datastores[store]["gc"] = {"last-run-endtime": int((NOW - timedelta(hours=1)).timestamp()),
                                            "last-run-state": "OK"}  # fmt: skip

    def sync_listing(self, now: datetime) -> None:
        """The hourly snapshot sync of both PBS into the database (with the `protected` flag)."""
        for conn_id, fake, store in ((self.src_id, self.src, SRC_STORE), (self.off_id, self.off, OFF_STORE)):
            rows = [
                {
                    "backup_type": s["backup-type"],
                    "backup_id": s["backup-id"],
                    "backup_time": s["backup-time"],
                    "encrypted": False,
                    "protected": s["protected"],
                }
                for s in fake.datastores[store]["snapshots"]
            ]
            db.replace_pbs_snapshots(conn_id, {(store, ""): rows})
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE pbs_connections SET last_sync_at = %s WHERE id = %s", (now, conn_id))
                conn.commit()
        observer.invalidate()

    def tick(self, now: datetime, *, listing: bool = True) -> None:
        for fake in (self.src, self.off):
            fake.now = now
        if listing:
            self.sync_listing(now)
        engine.tick(now, act=executor.act)

    def test_protect_at_the_source_pull_tick_protected_then_taken_back(self) -> None:
        db.set_conductor_datastore(*OFF_DS, mode="active")
        self.assertFalse(self.copy_flag(T1))  # the pull did not carry the flag
        self.tick(NOW)
        self.assertTrue(self.copy_flag(T1))
        self.assertEqual(len(self.puts()), 1)
        self.assertEqual([(t["kind"], t["snapshot_time"], t["ok"]) for t in self.own()], [("protect", T1, True)])
        self.tick(NOW + timedelta(minutes=1), listing=False)  # the listing does not show it yet: the overlay
        self.tick(NOW + timedelta(minutes=2))  # the listing shows it
        self.assertEqual(len(self.puts()), 1)
        # unprotected at the source: Backup Sentinel takes its own protection back, once
        self.src.request("PUT", f"/api2/json/admin/datastore/{SRC_STORE}/protected",
                         {"backup-type": "vm", "backup-id": "100", "backup-time": str(int(T1.timestamp())),
                          "protected": "0"})  # fmt: skip
        self.tick(NOW + timedelta(minutes=3))
        self.assertFalse(self.copy_flag(T1))
        self.tick(NOW + timedelta(minutes=4), listing=False)
        self.tick(NOW + timedelta(minutes=5))
        self.assertEqual([p["protected"] for p in self.puts()], ["1", "0"])
        self.assertEqual([p for p in self.puts() if p.get("backup-time") != str(int(T1.timestamp()))], [])
        self.assertEqual([m for m, _p, _d in self.src.calls if m != "GET"], ["PUT"])  # the source: only the human's
        self.assertEqual({r["mode"] for r in self.decisions() if r["kind"] in ("protect", "unprotect")}, {"active"})

    def test_a_human_protected_copy_with_an_unprotected_source_is_left_alone(self) -> None:
        db.set_conductor_datastore(*OFF_DS, mode="active")
        self.off.request("PUT", f"/api2/json/admin/datastore/{OFF_STORE}/protected",
                         {"backup-type": "vm", "backup-id": "100", "backup-time": str(int(T2.timestamp())),
                          "protected": "1"})  # fmt: skip
        before = len(self.puts())
        self.tick(NOW)
        self.tick(NOW + timedelta(minutes=1))
        self.assertTrue(self.copy_flag(T2))
        self.assertEqual([p["backup-time"] for p in self.puts()[before:]], [str(int(T1.timestamp()))])  # only T1

    def test_a_datastore_in_dry_run_records_would_protect_and_writes_nothing(self) -> None:
        db.set_conductor_datastore(*OFF_DS, mode="dry_run")
        self.tick(NOW)
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual(self.puts(), [])
        self.assertEqual(self.own(), [])
        rows = [r for r in self.decisions() if r["kind"] in ("protect", "unprotect")]
        self.assertEqual([(r["kind"], r["mode"], r["snapshot_time"], r["pbs_host"]) for r in rows],
                         [("protect", "dry_run", T1, OFF_HOST)])  # once: the virtual effect holds  # fmt: skip
        self.assertFalse(self.copy_flag(T1))

    def test_pause_stop_and_maintenance_of_the_offsite_pbs_hold_it(self) -> None:
        db.set_conductor_datastore(*OFF_DS, mode="active")
        for scope, key, state in (("global", "", "pause"), ("global", "", "stop"), ("pbs", OFF_HOST, "maintenance")):
            db.set_switch(scope, key, state, NOW + timedelta(hours=1), "admin")
            self.tick(NOW)
            self.assertEqual(self.puts(), [], state)
            db.clear_switch(scope, key)
        db.set_switch("pbs", SRC_HOST, "maintenance", NOW + timedelta(hours=1), "admin")  # the source's: no hold
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual(len(self.puts()), 1)

    def test_the_offsite_datastores_switch_decides_also_for_a_cluster_that_is_off(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        db.set_conductor_datastore(*OFF_DS, mode="active")
        self.tick(NOW)
        self.assertTrue(self.copy_flag(T1))
        self.assertEqual([(t["kind"], t["src_store"]) for t in self.own()], [("protect", SRC_STORE)])
        db.set_conductor_datastore(*OFF_DS, mode="off")
        self.off.request("PUT", f"/api2/json/admin/datastore/{OFF_STORE}/protected",
                         {"backup-type": "vm", "backup-id": "100", "backup-time": str(int(T1.timestamp())),
                          "protected": "0"})  # fmt: skip
        before = len(self.puts())
        self.tick(NOW + timedelta(minutes=1))
        self.assertEqual(len(self.puts()), before)  # off: nothing

    def test_the_latest_virtual_protect_outlives_the_decision_trimming(self) -> None:
        db.set_conductor_datastore(*OFF_DS, mode="dry_run")
        self.tick(NOW)
        later = NOW + timedelta(days=20)
        for fake in (self.src, self.off):
            fake.now = later
        self.sync_listing(later)
        db.finish_conductor_decisions(later, later - timedelta(days=14))  # older rows go, the latest protect stays
        self.tick(later)
        rows = [r for r in self.decisions() if r["kind"] in ("protect", "unprotect")]
        self.assertEqual([(r["kind"], r["decided_at"]) for r in rows], [("protect", NOW)])

    def test_a_403_holds_and_nothing_is_retried_before_the_next_listing(self) -> None:
        db.set_conductor_datastore(*OFF_DS, mode="active")
        self.off.deny(f"/admin/datastore/{OFF_STORE}/protected", "PUT")
        self.tick(NOW)
        self.tick(NOW + timedelta(minutes=1), listing=False)  # refused: unknown until the next listing
        self.tick(NOW + timedelta(minutes=2))  # listed again, still held by the 403
        self.assertEqual(len(self.puts()), 1)
        self.assertEqual([(t["kind"], t["ok"], t["detail"]) for t in self.own()], [("protect", False, "permission")])


class ReadinessTests(Base):
    def test_a_row_per_snapshot_info_in_dry_run_warning_when_active(self) -> None:
        ctx = readiness.Context(
            cluster={"id": self.cid}, mode="dry_run", nodes=(), pbs=(), pbs_storages=(), fleecing=(), routes=(),
            ds_modes={}, guests=1, problems=(), vmids=frozenset({100}), jobs=(), not_ready=frozenset(),
            protected_no_copy=(("vm100 (100)", 2, T1, "dry_run"), ("vm101 (101)", 1, T2, "active")),
            protection_ambiguous=((f"{OFF_HOST}/{OFF_STORE}/vm/102", f"{OFF_HOST} | {OFF_STORE}: vm102 vm/102"),), protection_unknown=(("vm103 (103)", 1),),
        )  # fmt: skip
        rows = readiness._CHECKS["protected_copy"](ctx, None)
        self.assertEqual([(r.ok, r.info) for r in rows], [(None, True), (False, True), (None, True), (None, True)])
        self.assertIn("vm100 (100)", rows[0].title)
        self.assertIn("26.11.2026", rows[0].title)
        self.assertIn("2", rows[0].title)
        self.assertIn("nicht eindeutig", rows[2].title)
        self.assertIn("unbekanntem Ausgang", rows[3].title)
        view = readiness.view(rows)
        self.assertEqual([g["total"] for g in view["groups"]], [0, 0])  # never counted
        self.assertEqual(readiness._CHECKS["protected_copy"](replace_ctx(ctx), None), [])

    def test_the_context_reads_the_last_tick(self) -> None:
        self.assertEqual(readiness.protection_notes(self.cid, {}), readiness._Protection())  # before the first tick


def replace_ctx(ctx):
    from dataclasses import replace

    return replace(ctx, protected_no_copy=(), protection_ambiguous=(), protection_unknown=())


if __name__ == "__main__":
    unittest.main()
