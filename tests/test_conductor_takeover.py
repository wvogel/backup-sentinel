"""Switching a datastore to active through a checked takeover, and handing it back, against the fake PBS
and the database (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

from fake_pbs import FakePbs, _error

from app import db
from app.services.conductor import emergency, executor, job_tidy, pbs_write, readiness, takeover

HOST = "pbs-frankfurt.example.com"
STORE = "nas-a"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
AUTHID = "sentinel@pbs!conductor"
BY = "alice@example.com"
DAILY = {"keep-daily": 30, "keep-monthly": 6}


def setUpModule() -> None:
    db.init_db()


class TakeoverTestCase(unittest.TestCase):
    def setUp(self) -> None:
        readiness.reset()
        executor.reset()
        emergency.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "TRUNCATE clusters, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs,"
                " conductor_decisions, conductor_tasks, conductor_takeover RESTART IDENTITY CASCADE"
            )
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", "https://pve-berlin.example.de:8006", "secret")
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.upsert_pbs_connection(
            self.cid,
            {
                "name": "pbs-frankfurt",
                "api_url": f"https://{HOST}:8007",
                "api_token_id": AUTHID,
                "api_token_secret": "s",
            },
        )
        self.conn = executor.connection_for(HOST)
        self.fake = FakePbs(HOST)
        self.fake.now = NOW
        self.fake.add_datastore(STORE, **{"gc-schedule": "daily"})
        self.fake.permissions[f"/datastore/{STORE}"] = {"Datastore.Modify": 1, "Datastore.Verify": 1}
        patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        self.fake.patch(patcher)
        self.dry_run(hours=48)
        self.audit_start = self.last_audit_id()

    # --- helpers ---

    def dry_run(self, hours: float) -> None:
        db.set_conductor_datastore(HOST, STORE, mode="dry_run")
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE conductor_datastore SET dry_run_since = %s WHERE pbs_host = %s AND store = %s",
                (NOW - timedelta(hours=hours), HOST, STORE),
            )
            conn.commit()

    def last_audit_id(self) -> int:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT coalesce(max(id), 0) AS n FROM settings_audit_log")
            return cur.fetchone()["n"]

    def audits(self, event: str) -> list[dict]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM settings_audit_log WHERE key = %s AND id > %s ORDER BY id", (event, self.audit_start)
            )
            return [dict(r) for r in cur.fetchall()]

    def writes(self) -> list[tuple[str, str, dict]]:
        return [c for c in self.fake.calls if c[0] != "GET"]

    def mode(self) -> str:
        return db.get_conductor_datastore(HOST, STORE)["mode"]

    def jobs(self) -> None:
        self.fake.add_job("prune", "daily-prune", store=STORE, schedule="0:30", **{"keep-daily": 14, "keep-monthly": 3})
        self.fake.add_job("verify", "v-1234abcd-0001", store=STORE, schedule="sat 1:00", **{"outdated-after": 30})

    def take(self, *, tidy: bool = False, **kw) -> takeover.TakeResult:
        """A takeover. `tidy=False`: the state right after the jobs were switched off, before `job_tidy` deleted
        them (also what a PBS that refused the deletes is left in) - what the older tests here look at."""
        if tidy:
            return takeover.take(HOST, STORE, BY, NOW, **kw)
        with mock.patch.object(job_tidy, "tidy", return_value=job_tidy.Tidied()):
            return takeover.take(HOST, STORE, BY, NOW, **kw)

    # --- no dead jobs: what is off is deleted, a note verify job stays ---

    def test_a_takeover_deletes_what_is_off_and_leaves_one_note_verify_job(self) -> None:
        self.jobs()
        self.fake.add_job("prune", "old-prune", store=STORE, schedule="sun 0:15", disable=True, **{"keep-last": 1})
        self.fake.add_job("verify", "v-noschedule-0001", store=STORE)
        self.fake.add_job("verify", "other-store", store="nas-b")
        self.fake.add_datastore("nas-b")
        self.assertTrue(self.take(tidy=True).ok)
        emergency_ids = {i for i in self.fake.jobs["prune"] if i.startswith("bs-emg-")}
        self.assertEqual(set(self.fake.jobs["prune"]) - emergency_ids, set())
        note = job_tidy.note_id(STORE)
        self.assertEqual(set(self.fake.jobs["verify"]), {note, "other-store"})  # another datastore's: untouched
        self.assertNotIn("schedule", self.fake.jobs["verify"][note])
        self.assertTrue(self.fake.jobs["verify"][note]["comment"].startswith("backup-sentinel"))
        # The remembered jobs stay remembered (marked deleted); the ones that were off before are not remembered.
        rows = {r["job_id"]: r for r in db.list_takeover(HOST, STORE) if r["kind"] in ("prune_job", "verify_job")}
        self.assertEqual(set(rows), {"daily-prune", "v-1234abcd-0001"})
        self.assertTrue(all(r["original"][job_tidy.DELETED] for r in rows.values()))
        self.assertEqual(rows["daily-prune"]["original"]["schedule"], "0:30")
        (audit,) = self.audits("conductor.jobs_tidied")
        for text in ("prune job daily-prune (remembered)", "prune job old-prune (was off before)", '"keep-last": 1',
                     "verify job v-noschedule-0001 (was off before)", f"note verify job {note} created"):  # fmt: skip
            self.assertIn(text, audit["new_value"])

    def test_a_hand_back_creates_the_deleted_jobs_again_and_removes_the_note_job(self) -> None:
        self.jobs()
        before = {k: {i: dict(j) for i, j in v.items()} for k, v in self.fake.jobs.items()}
        self.assertTrue(self.take(tidy=True).ok)
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertTrue(back.ok, back)
        self.assertEqual({(i.kind, i.job_id) for i in back.restored},
                         {("prune_job", "daily-prune"), ("verify_job", "v-1234abcd-0001"), ("gc_schedule", "")})  # fmt: skip
        self.assertEqual(self.fake.jobs, before)  # exactly as they were; no note job, no emergency job
        self.assertEqual(db.list_takeover(HOST, STORE), [])

    def test_a_job_someone_made_again_meanwhile_is_left_alone_by_the_hand_back(self) -> None:
        self.jobs()
        self.assertTrue(self.take(tidy=True).ok)
        self.fake.add_job("verify", "v-1234abcd-0001", store=STORE, schedule="daily", **{"outdated-after": 30})
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertEqual([(i.job_id, why) for i, why in back.skipped], [("v-1234abcd-0001", "changed")])
        self.assertEqual(self.fake.jobs["verify"]["v-1234abcd-0001"]["schedule"], "daily")

    def test_a_refused_delete_leaves_the_job_off_and_remembered_as_before(self) -> None:
        self.jobs()
        refuse = mock.patch.object(pbs_write, "delete_off_job", side_effect=_error(403, "DELETE", "/config/x", "no"))
        with refuse:
            self.assertTrue(self.take(tidy=True).ok)  # the takeover itself stands
        self.assertIs(self.fake.jobs["prune"]["daily-prune"]["disable"], True)
        rows = [r for r in db.list_takeover(HOST, STORE) if r["kind"] in ("prune_job", "verify_job")]
        self.assertFalse(any(job_tidy.DELETED in r["original"] for r in rows))
        self.assertIn("NOT done", self.audits("conductor.jobs_tidied")[0]["new_value"])
        self.assertTrue(takeover.hand_back(HOST, STORE, BY, NOW).ok)
        self.assertNotIn("disable", self.fake.jobs["prune"]["daily-prune"])

    def test_the_sweep_catches_up_on_a_datastore_that_is_active_already(self) -> None:
        self.jobs()
        self.assertTrue(self.take().ok)  # as before this release: switched off, still on the PBS
        self.store_jobs()
        with mock.patch.object(job_tidy.observer, "_switches", return_value=(None, True, {})):
            job_tidy.sweep(NOW)  # the global stop: nothing is written
        self.assertIn("daily-prune", self.fake.jobs["prune"])
        job_tidy.sweep(NOW)
        self.assertNotIn("daily-prune", self.fake.jobs["prune"])
        self.assertEqual(set(self.fake.jobs["verify"]), {job_tidy.note_id(STORE)})
        # The stored configurations are an hour old at most: the PBS is not asked again before that.
        self.fake.calls.clear()
        job_tidy.sweep(NOW + timedelta(minutes=30))
        self.assertEqual(self.fake.calls, [])
        self.store_jobs()
        self.fake.calls.clear()
        job_tidy.sweep(NOW + timedelta(hours=2))  # nothing left to do: no PBS call at all
        self.assertEqual(self.fake.calls, [])

    def test_the_sweep_leaves_a_datastore_that_is_not_active_alone(self) -> None:
        self.fake.add_job("verify", "v-noschedule-0001", store=STORE)
        self.store_jobs()
        job_tidy.sweep(NOW)
        self.assertEqual(self.writes(), [])

    def store_jobs(self) -> None:
        """The hourly job-config sync: what is on the fake PBS now becomes the stored configurations."""
        from app.services import pbs

        conn = dict(self.conn)
        db.replace_scheduled_jobs(("pbs", conn["id"]), pbs.fetch_pbs_job_configs(conn))

    # --- refusals ---

    def test_take_refuses_on_a_missing_right(self) -> None:
        self.jobs()
        del self.fake.permissions[f"/datastore/{STORE}"]
        result = self.take()
        self.assertFalse(result.ok)
        self.assertIn("ds_rights", [c.key for c in result.refused])
        row = next(c for c in result.refused if c.key == "ds_rights")
        self.assertIn("DatastoreAdmin", row.fix)
        self.assertIn(f"/datastore/{STORE}", row.fix)
        self.assertIn(AUTHID, row.fix)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.mode(), "dry_run")
        self.assertEqual(db.list_takeover(HOST, STORE, open_only=False), [])
        self.assertEqual(self.audits("conductor.activate"), [])

    def test_take_refuses_when_off_and_needs_no_minimum_time_in_dry_run(self) -> None:
        # The operator removed the 24 h minimum on 2026-11-29: an hour of dry run is enough for the gate.
        from app.services.conductor import readiness

        self.dry_run(hours=1)
        self.assertTrue(readiness._dry_run_row(db.get_conductor_datastore(HOST, STORE), NOW).ok)
        db.set_conductor_datastore(HOST, STORE, mode="off")
        self.assertIn("ds_dry_run", [c.key for c in self.take().refused])
        self.assertEqual(self.writes(), [])

    def test_take_refuses_when_the_pbs_is_unreachable_or_in_maintenance(self) -> None:
        self.fake.datastores[STORE]["maintenance-mode"] = "read-only"
        self.assertIn("ds_maintenance", [c.key for c in self.take().refused])
        self.fake.deny("/version")
        refused = self.take().refused
        self.assertIn("ds_reachable", [c.key for c in refused])
        self.assertEqual(self.writes(), [])

    def test_a_namespace_list_that_cannot_be_read_refuses(self) -> None:
        self.fake.deny(f"/admin/datastore/{STORE}/namespace")
        result = self.take()
        self.assertIn("ds_retention", [c.key for c in result.refused])
        self.assertEqual(self.writes(), [])

    # --- the takeover ---

    def test_take_disables_remembers_and_switches(self) -> None:
        self.jobs()
        seen: list[tuple[str, int]] = []
        real = db.remember_takeover

        def remember(*args, **kwargs):
            seen.append((args[2], len(self.writes())))  # (kind, writes sent before it)
            return real(*args, **kwargs)

        with mock.patch.object(db, "remember_takeover", side_effect=remember):
            result = self.take()
        self.assertTrue(result.ok, result)
        # Each remember came before its own write: the k-th remember saw k-1 writes.
        self.assertEqual(seen, [("prune_job", 0), ("verify_job", 1), ("gc_schedule", 2)])
        self.assertEqual([(m, p) for m, p, _d in self.writes()], [
            ("PUT", "/config/prune/daily-prune"),
            ("PUT", "/config/verify/v-1234abcd-0001"),
            ("PUT", f"/config/datastore/{STORE}"),
        ])  # fmt: skip
        self.assertIs(self.fake.jobs["prune"]["daily-prune"]["disable"], True)
        self.assertNotIn("schedule", self.fake.jobs["verify"]["v-1234abcd-0001"])
        self.assertNotIn("gc-schedule", self.fake.datastores[STORE])
        row = db.get_conductor_datastore(HOST, STORE)
        self.assertEqual((row["mode"], row["active_since"]), ("active", NOW))
        remembered = db.list_takeover(HOST, STORE)
        self.assertEqual([r["kind"] for r in remembered], ["prune_job", "verify_job", "gc_schedule"])
        self.assertEqual(remembered[0]["original"]["schedule"], "0:30")
        self.assertEqual(remembered[2]["original"], {"gc-schedule": "daily"})
        (audit,) = self.audits("conductor.activate")
        self.assertIn("dry_run -> active", audit["new_value"])
        self.assertIn("prune job daily-prune", audit["new_value"])
        self.assertIn("gc schedule 'daily'", audit["new_value"])

    def test_a_job_already_off_is_neither_remembered_nor_touched(self) -> None:
        self.fake.add_job("prune", "old-prune", store=STORE, schedule="sun 0:15", disable=True, **{"keep-last": 1})
        self.fake.add_job("verify", "v-noschedule-0001", store=STORE)
        self.fake.add_job("prune", "other-store", store="nas-b", schedule="daily", **{"keep-last": 1})
        result = self.take()
        self.assertTrue(result.ok, result)
        self.assertEqual([i.kind for i in result.disabled], ["gc_schedule"])
        self.assertEqual([r["kind"] for r in db.list_takeover(HOST, STORE)], ["gc_schedule"])
        self.assertEqual([p for _m, p, _d in self.writes()], [f"/config/datastore/{STORE}"])

    def test_sentinels_own_jobs_are_left_alone(self) -> None:
        self.fake.add_job("prune", "bs-emergency-1", store=STORE, schedule="daily", comment="backup-sentinel emergency",
                          **{"keep-last": 1})  # fmt: skip
        self.assertTrue(self.take().ok)
        self.assertNotIn("disable", self.fake.jobs["prune"]["bs-emergency-1"])

    def test_take_adopts_the_prune_jobs_retention_only_where_none_is_set(self) -> None:
        for ns in ("a", "b", "c/deep"):
            self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns=ns)
        # A job without ns covers every namespace; a second one on "c" adds keep-weekly there.
        self.fake.add_job("prune", "all", store=STORE, schedule="daily", **{"keep-daily": 30, "keep-monthly": 6})
        self.fake.add_job(
            "prune", "c-only", store=STORE, schedule="daily", ns="c", **{"keep-daily": 7, "keep-weekly": 4}
        )
        own_daily, own_weekly = {"keep-daily": 60, "keep-monthly": 12}, {"keep-daily": 30, "keep-monthly": 6}
        db.set_conductor_namespace(HOST, STORE, "b", own_daily, own_weekly)
        result = self.take()
        self.assertTrue(result.ok, result)
        for ns in ("", "a"):
            row = db.get_conductor_namespace(HOST, STORE, ns)
            self.assertEqual(
                (row["retention_daily"], row["retention_weekly"], row["no_prune"]), (DAILY, DAILY, False), ns
            )
        b = db.get_conductor_namespace(HOST, STORE, "b")
        self.assertEqual((b["retention_daily"], b["retention_weekly"]), (own_daily, own_weekly))
        merged = {"keep-daily": 30, "keep-weekly": 4, "keep-monthly": 6}  # the most generous per option
        for ns in ("c", "c/deep"):
            row = db.get_conductor_namespace(HOST, STORE, ns)
            self.assertEqual((row["retention_daily"], row["retention_weekly"]), (merged, merged), ns)
        (audit,) = self.audits("conductor.activate")
        self.assertIn("adopted", audit["new_value"])

    def test_a_job_without_keep_and_a_namespace_no_job_covers_become_do_not_prune(self) -> None:
        for ns in ("keep-all", "free", "deep/er"):
            self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns=ns)
        self.fake.add_job("prune", "nothing", store=STORE, schedule="daily", ns="keep-all")
        self.fake.add_job(
            "prune", "shallow", store=STORE, schedule="daily", ns="deep", **{"keep-last": 3}, **{"max-depth": 0}
        )
        self.assertTrue(self.take().ok)
        for ns in ("", "keep-all", "free", "deep/er"):
            row = db.get_conductor_namespace(HOST, STORE, ns)
            self.assertTrue(row["no_prune"], ns)
            self.assertEqual(row["retention_daily"], None, ns)
        deep = db.get_conductor_namespace(HOST, STORE, "deep")
        self.assertEqual((deep["retention_daily"], deep["no_prune"]), ({"keep-last": 3}, False))

    def test_a_stricter_retention_refuses_unless_confirmed_for_exactly_that_namespace(self) -> None:
        for ns in ("a", "b"):
            self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns=ns)
        self.fake.add_job("prune", "all", store=STORE, schedule="daily", **{"keep-daily": 30, "keep-monthly": 6})
        # Weekly guests in "a" would keep only 5 weeklies: keep-daily absent there = stricter.
        db.set_conductor_namespace(HOST, STORE, "a", {"keep-daily": 30, "keep-monthly": 6}, {"keep-weekly": 5})
        result = self.take()
        self.assertFalse(result.ok)
        (row,) = [c for c in result.refused if c.key == "ds_retention:a"]
        self.assertEqual(row.confirm, f"{STORE}/a")
        self.assertEqual(self.writes(), [])
        self.assertFalse(self.take(confirmed=[f"{STORE}/b"]).ok)  # another namespace's confirmation does not count
        result = self.take(confirmed=[f"{STORE}/a"])
        self.assertTrue(result.ok, result)
        self.assertEqual(result.confirmed, [f"{STORE}/a"])
        (audit,) = self.audits("conductor.activate")
        self.assertIn(f"confirmed stricter retention: {STORE}/a", audit["new_value"])
        a = db.get_conductor_namespace(HOST, STORE, "a")
        self.assertEqual(a["retention_weekly"], {"keep-weekly": 5})  # Backup Sentinel's own setting stays

    def test_pruning_where_no_job_prunes_today_is_stricter(self) -> None:
        db.set_conductor_namespace(HOST, STORE, "", {"keep-last": 10}, None)
        refused = self.take().refused
        self.assertEqual([c.key for c in refused], ["ds_retention:"])
        db.set_conductor_namespace(HOST, STORE, "", None, None, no_prune=True)
        self.assertTrue(self.take().ok)

    def test_guest_overrides_are_counted_not_compared(self) -> None:
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns="a")
        self.fake.add_job("prune", "all", store=STORE, schedule="daily", **{"keep-daily": 30})
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', 100, 'vm100',"
                " 'daily') RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            conn.commit()
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "a"}],
        )
        db.set_conductor_cluster(self.cid, default_storage="pbs-a")
        db.upsert_guest_conductor(vm_id, c_retention={"keep-last": 1})  # far stricter, but the guest's own choice
        insp = readiness.datastore_inspection(HOST, STORE, now=NOW)
        (plan,) = [p for p in insp.namespaces if p.ns == "a"]
        self.assertEqual(plan.overrides, 1)
        self.assertFalse(plan.stricter)
        self.assertTrue(self.take().ok)

    # --- failures half-way ---

    def test_take_stopping_half_way_can_be_handed_back(self) -> None:
        self.jobs()
        self.fake.add_job("prune", "weekly-prune", store=STORE, schedule="sat 18:15", **{"keep-weekly": 8})
        self.fake.deny("/config/verify/", method="PUT")
        result = self.take()
        self.assertFalse(result.ok)
        self.assertIn("verify job v-1234abcd-0001", result.failed)
        self.assertEqual([i.job_id for i in result.disabled], ["daily-prune", "weekly-prune"])
        self.assertEqual(self.mode(), "dry_run")
        self.assertEqual(self.fake.datastores[STORE]["gc-schedule"], "daily")  # never reached
        self.assertEqual([r["job_id"] for r in db.list_takeover(HOST, STORE)], ["daily-prune", "weekly-prune"])
        (audit,) = self.audits("conductor.activate")
        self.assertIn("dry_run -> dry_run (stopped", audit["new_value"])
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertTrue(back.ok, back)
        self.assertEqual(sorted(i.job_id for i in back.restored), ["daily-prune", "weekly-prune"])
        for job_id in ("daily-prune", "weekly-prune"):
            self.assertNotIn("disable", self.fake.jobs["prune"][job_id])
        self.assertEqual(self.fake.jobs["verify"]["v-1234abcd-0001"]["schedule"], "sat 1:00")
        self.assertEqual(db.list_takeover(HOST, STORE), [])

    def test_a_write_without_answer_stays_remembered(self) -> None:
        self.jobs()
        unknown = takeover.APIError("timed out")
        with mock.patch.object(pbs_write, "set_job_disabled", side_effect=unknown):
            result = self.take()
        self.assertFalse(result.ok)
        self.assertEqual([r["job_id"] for r in db.list_takeover(HOST, STORE)], ["daily-prune"])

    def test_a_changed_digest_is_read_again_and_retried_once(self) -> None:
        self.jobs()
        real = pbs_write.set_job_disabled
        calls = []

        def once_stale(*args, **kwargs):
            calls.append(args[2])
            if len(calls) == 1:
                raise _error(400, "PUT", "/config/prune/daily-prune", "detected modified configuration - file changed")
            return real(*args, **kwargs)

        with mock.patch.object(pbs_write, "set_job_disabled", side_effect=once_stale):
            self.assertTrue(self.take().ok)
        self.assertEqual(calls[:2], ["daily-prune", "daily-prune"])

        def always_stale(*args, **kwargs):
            raise _error(400, "PUT", "/config/x", "detected modified configuration - file changed")

        takeover.hand_back(HOST, STORE, BY, NOW)
        self.dry_run(hours=48)
        with mock.patch.object(pbs_write, "set_job_disabled", side_effect=always_stale) as stale:
            result = self.take()
        self.assertFalse(result.ok)
        self.assertEqual(stale.call_count, 2)
        self.assertEqual(self.mode(), "dry_run")

    # --- hand back ---

    def test_hand_back_restores_exactly_what_was_disabled(self) -> None:
        self.jobs()
        self.fake.add_job("prune", "old-prune", store=STORE, schedule="sun 0:15", disable=True, **{"keep-last": 1})
        before = {k: {i: dict(j) for i, j in v.items()} for k, v in self.fake.jobs.items()}
        self.assertTrue(self.take().ok)
        self.fake.calls.clear()
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertTrue(back.ok, back)
        self.assertEqual(self.fake.jobs, before)
        self.assertEqual(self.fake.datastores[STORE]["gc-schedule"], "daily")
        self.assertEqual(self.mode(), "dry_run")
        self.assertEqual(db.list_takeover(HOST, STORE), [])
        self.assertNotIn("/config/prune/old-prune", [p for _m, p, _d in self.writes()])
        (audit,) = self.audits("conductor.hand_back")
        self.assertIn("active -> dry_run", audit["new_value"])
        # A second hand-back has nothing left to do.
        self.fake.calls.clear()
        self.assertTrue(takeover.hand_back(HOST, STORE, BY, NOW).ok)
        self.assertEqual(self.writes(), [])

    def test_reads_past_the_preview_deadline_are_unknown_never_ok(self) -> None:
        import time

        self.jobs()
        real = self.fake.request

        def slow(method, path, data=None):
            if method == "GET" and path.endswith(f"/config/datastore/{STORE}"):
                time.sleep(0.4)  # the deadline passes during this read
            return real(method, path, data)

        with mock.patch.object(readiness, "DS_DEADLINE", 0.3), mock.patch.object(self.fake, "request", slow):
            insp = readiness.inspect_datastore(HOST, STORE, now=NOW)
        by_key = {c.key: c for c in insp.checks}
        self.assertIs(by_key["ds_reachable"].ok, True)  # read in time
        self.assertIsNone(by_key["ds_jobs"].ok)  # not read in time: unknown
        from app.i18n import t

        self.assertIn(t("readiness.why_deadline"), by_key["ds_jobs"].detail)
        self.assertEqual(insp.namespaces, ())
        self.assertIn("ds_jobs", [c.key for c in insp.blocking()])

    def test_the_switch_lock_lives_outside_the_pool_and_goes_with_its_connection(self) -> None:
        with takeover.switching(HOST, STORE) as got:
            self.assertTrue(got)
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT pg_backend_pid() AS me")
                pooled = cur.fetchone()["me"]
                cur.execute("SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted")
                holders = {r["pid"] for r in cur.fetchall()}
            self.assertTrue(holders)
            self.assertNotIn(pooled, holders)
            with takeover.switching(HOST, STORE) as again:
                self.assertFalse(again)
        with takeover.switching(HOST, STORE) as got:
            self.assertTrue(got)

    def test_a_tick_holding_the_lock_delays_the_hand_back_until_it_finished(self) -> None:
        import threading
        import time

        from app.services.conductor.engine import CONDUCTOR_LOCK_ID

        self.jobs()
        self.assertTrue(self.take().ok)
        held, release, seen = threading.Event(), threading.Event(), {}

        def tick() -> None:
            with db.advisory_lock(CONDUCTOR_LOCK_ID) as lock:
                self.assertTrue(lock.acquired)
                held.set()
                release.wait(5)
                seen["mode_at_tick_end"] = self.mode()  # the hand back has not switched yet

        worker = threading.Thread(target=tick)
        worker.start()
        held.wait(5)
        threading.Timer(0.6, release.set).start()
        started = time.monotonic()
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        worker.join(5)
        self.assertTrue(back.ok, back)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)  # it waited for the tick
        self.assertEqual(seen["mode_at_tick_end"], "active")
        self.assertEqual(self.mode(), "dry_run")

    def test_a_tick_holding_the_lock_too_long_refuses_the_hand_back_with_nothing_changed(self) -> None:
        from app.services.conductor.engine import CONDUCTOR_LOCK_ID

        self.jobs()
        self.assertTrue(self.take().ok)
        self.fake.calls.clear()
        with mock.patch.object(takeover, "LOCK_WAIT", 0.3), db.advisory_lock(CONDUCTOR_LOCK_ID) as lock:
            self.assertTrue(lock.acquired)
            back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertFalse(back.ok)
        self.assertTrue(back.tick_busy)
        self.assertEqual(self.mode(), "active")
        self.assertEqual(self.writes(), [])
        self.assertTrue(takeover.hand_back(HOST, STORE, BY, NOW).ok)  # once the tick is done it works

    def test_hand_back_reports_a_job_that_is_gone(self) -> None:
        self.jobs()
        self.fake.add_job("prune", "edited", store=STORE, schedule="8:00", **{"keep-last": 4})
        self.assertTrue(self.take().ok)
        del self.fake.jobs["prune"]["daily-prune"]
        self.fake.jobs["prune"]["edited"]["keep-last"] = 9  # changed on the PBS since
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertTrue(back.ok)
        self.assertEqual(
            sorted((i.job_id, why) for i, why in back.skipped), [("daily-prune", "gone"), ("edited", "changed")]
        )
        self.assertIs(self.fake.jobs["prune"]["edited"]["disable"], True)  # left as it is
        self.assertEqual(self.fake.jobs["verify"]["v-1234abcd-0001"]["schedule"], "sat 1:00")
        # The gone one is closed; the changed one stays open, marked, so the dialog lists it as still off.
        (still,) = db.list_takeover(HOST, STORE)
        self.assertEqual((still["job_id"], still["original"]["skipped"]), ("edited", "changed"))
        (audit,) = self.audits("conductor.hand_back")
        self.assertIn("skipped: prune job edited (changed), prune job daily-prune (gone)", audit["new_value"])

    def test_a_changed_job_is_reported_and_restored_once_it_is_back_as_it_was(self) -> None:
        self.jobs()
        self.assertTrue(self.take().ok)
        self.fake.jobs["prune"]["daily-prune"]["keep-daily"] = 99
        with mock.patch.object(emergency, "remove") as remove:
            back = takeover.hand_back(HOST, STORE, BY, NOW)
            self.assertEqual([(i.job_id, why) for i, why in back.skipped], [("daily-prune", "changed")])
            remove.assert_not_called()  # the emergency job stays: the datastore's only pruning now
            # The operator puts it back as it was and switches it on by hand: the next hand-back closes it.
            self.fake.jobs["prune"]["daily-prune"]["keep-daily"] = 14
            del self.fake.jobs["prune"]["daily-prune"]["disable"]
            self.fake.calls.clear()
            again = takeover.hand_back(HOST, STORE, BY, NOW)
            self.assertEqual([i.job_id for i in again.restored], ["daily-prune"])
            self.assertEqual(again.skipped, [])
            self.assertEqual(self.writes(), [])  # already as it was: nothing sent
            remove.assert_called_once_with(HOST, STORE)
        self.assertEqual(db.list_takeover(HOST, STORE), [])

    def test_the_emergency_job_stays_when_a_restore_fails(self) -> None:
        self.jobs()
        self.assertTrue(self.take().ok)
        self.fake.deny("/config/verify/", method="PUT")
        with mock.patch.object(emergency, "remove") as remove:
            back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertFalse(back.ok)
        remove.assert_not_called()

    # --- fix round 1 ---

    def pull_root(self) -> None:
        db.upsert_conductor_route(
            src_host="pbs-berlin.example.com", src_store="nas-b", src_ns="", dst_host=HOST, dst_store=STORE,
            dst_ns="offsite", remote_name="r",
        )  # fmt: skip
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns="offsite")
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns="offsite/site-a")

    def test_a_pull_root_adopts_the_most_generous_retention_of_its_sub_namespaces(self) -> None:
        self.pull_root()
        self.fake.add_job(
            "prune", "root", store=STORE, schedule="daily", ns="offsite", **{"max-depth": 0, "keep-last": 1}
        )
        self.fake.add_job("prune", "site-a", store=STORE, schedule="daily", ns="offsite/site-a", **{"keep-daily": 30})
        insp = readiness.datastore_inspection(HOST, STORE, now=NOW)
        sub = next(p for p in insp.namespaces if p.ns == "offsite/site-a")
        self.assertEqual((sub.follows, sub.stricter), ("offsite", False))
        self.assertTrue(self.take().ok)
        root = db.get_conductor_namespace(HOST, STORE, "offsite")
        merged = {"keep-last": 1, "keep-daily": 30}
        self.assertEqual((root["retention_daily"], root["retention_weekly"], root["no_prune"]), (merged, merged, False))

    def test_a_merged_root_retention_that_loses_against_one_source_needs_the_confirmation(self) -> None:
        # PBS's prune is not monotone: the merge {keep-monthly 5, keep-weekly 1} can delete the only snapshot of
        # a month the root's own job {keep-monthly 5} keeps. Never a silent ✓.
        self.pull_root()
        self.fake.add_job(
            "prune", "root", store=STORE, schedule="daily", ns="offsite", **{"max-depth": 0, "keep-monthly": 5}
        )
        self.fake.add_job("prune", "site-a", store=STORE, schedule="daily", ns="offsite/site-a", **{"keep-weekly": 1})
        insp = readiness.datastore_inspection(HOST, STORE, now=NOW)
        root = next(p for p in insp.namespaces if p.ns == "offsite")
        sub = next(p for p in insp.namespaces if p.ns == "offsite/site-a")
        self.assertEqual((root.adopt, root.stricter), ("keep", True))
        self.assertFalse(sub.stricter)  # the merge keeps what the follower's own job keeps
        result = self.take()
        self.assertEqual([c.confirm for c in result.refused], [f"{STORE}/offsite"])
        self.assertTrue(self.take(confirmed=[f"{STORE}/offsite"]).ok)
        merged = {"keep-weekly": 1, "keep-monthly": 5}
        self.assertEqual(db.get_conductor_namespace(HOST, STORE, "offsite")["retention_weekly"], merged)

    def test_several_jobs_on_one_namespace_are_compared_together_with_their_merge(self) -> None:
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns="a")
        self.fake.add_job("prune", "monthly", store=STORE, schedule="daily", ns="a", **{"keep-monthly": 5})
        self.fake.add_job("prune", "weekly", store=STORE, schedule="daily", ns="a", **{"keep-weekly": 1})
        insp = readiness.datastore_inspection(HOST, STORE, now=NOW)
        plan = next(p for p in insp.namespaces if p.ns == "a")
        self.assertEqual((plan.adopt, plan.today.rules), ("keep", ({"keep-monthly": 5}, {"keep-weekly": 1})))
        # Both jobs prune today; what they leave together, the merged rule keeps (simulated): no confirmation.
        self.assertFalse(plan.stricter)

    def test_a_sub_namespace_no_job_prunes_makes_the_root_do_not_prune(self) -> None:
        self.pull_root()
        self.fake.add_job(
            "prune", "root", store=STORE, schedule="daily", ns="offsite", **{"max-depth": 0, "keep-last": 1}
        )
        self.assertTrue(self.take().ok)
        self.assertTrue(db.get_conductor_namespace(HOST, STORE, "offsite")["no_prune"])

    def test_a_root_with_its_own_stricter_offsite_setting_makes_the_sub_namespace_confirmable(self) -> None:
        self.pull_root()
        self.fake.add_job(
            "prune", "root", store=STORE, schedule="daily", ns="offsite", **{"max-depth": 0, "keep-last": 1}
        )
        self.fake.add_job("prune", "site-a", store=STORE, schedule="daily", ns="offsite/site-a", **{"keep-daily": 30})
        db.set_conductor_namespace(HOST, STORE, "offsite", {"keep-last": 1}, {"keep-last": 1})
        result = self.take()
        self.assertEqual([c.confirm for c in result.refused], [f"{STORE}/offsite/site-a"])
        self.assertTrue(self.take(confirmed=[f"{STORE}/offsite/site-a"]).ok)

    def test_a_sub_namespace_following_a_root_gets_no_rows_of_its_own(self) -> None:
        self.pull_root()
        self.fake.add_job("prune", "all", store=STORE, schedule="daily", **{"keep-daily": 30})
        self.assertTrue(self.take().ok)
        self.assertEqual(db.get_conductor_namespace(HOST, STORE, "offsite")["retention_weekly"], {"keep-daily": 30})
        self.assertIsNone(db.get_conductor_namespace(HOST, STORE, "offsite/site-a"))  # it follows the root

    def test_a_follower_set_to_do_not_prune_is_never_stricter(self) -> None:
        self.pull_root()
        db.set_conductor_namespace(HOST, STORE, "offsite", {"keep-last": 1}, {"keep-last": 1})
        db.set_conductor_namespace(HOST, STORE, "offsite/site-a", None, None, no_prune=True)
        self.fake.add_job("prune", "all", store=STORE, schedule="daily", **{"keep-last": 1})
        insp = readiness.datastore_inspection(HOST, STORE, now=NOW)
        (sub,) = [p for p in insp.namespaces if p.ns == "offsite/site-a"]
        self.assertEqual((sub.follows, dict(sub.sentinel[0][1]), sub.stricter), ("offsite", {}, False))

    def test_an_item_left_off_can_be_marked_done_without_touching_the_pbs(self) -> None:
        self.jobs()
        self.assertTrue(self.take().ok)
        self.fake.jobs["prune"]["daily-prune"]["keep-daily"] = 99
        takeover.hand_back(HOST, STORE, BY, NOW)
        (row,) = db.list_takeover(HOST, STORE)
        self.fake.calls.clear()
        self.assertFalse(takeover.dismiss(HOST, "nas-b", row["id"], BY, NOW).ok)  # not this datastore's row
        self.assertTrue(takeover.dismiss(HOST, STORE, row["id"], BY, NOW).ok)
        self.assertEqual(self.writes(), [])  # nothing switched on (the emergency removal only reads: no job here)
        self.assertEqual(db.list_takeover(HOST, STORE), [])
        self.assertIs(self.fake.jobs["prune"]["daily-prune"]["disable"], True)  # not switched on
        (audit,) = self.audits("conductor.takeover_dismiss")
        for text in ("prune_job", "daily-prune", "keep-daily"):
            self.assertIn(text, audit["new_value"])
        self.assertFalse(takeover.dismiss(HOST, STORE, row["id"], BY, NOW).ok)  # closed already

    # --- fix round 2: the emergency job is not orphaned; dismiss only what is meant ---

    def with_emergency(self) -> None:
        """A group in the root namespace the hourly sync knows: the takeover creates an emergency job there."""
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1))
        db.replace_pbs_snapshots(
            self.conn["id"],
            {(STORE, ""): [{"backup_type": "vm", "backup_id": "100", "backup_time": int(NOW.timestamp()) - 86400}]},
        )

    def emergency_jobs(self) -> list[str]:
        return [j for j in self.fake.jobs["prune"] if emergency.is_emergency_job(self.fake.jobs["prune"][j])]

    def test_dismissing_the_last_changed_item_removes_the_emergency_job(self) -> None:
        self.with_emergency()
        self.jobs()
        self.assertTrue(self.take().ok)
        self.assertEqual(len(self.emergency_jobs()), 1)
        self.fake.jobs["prune"]["daily-prune"]["keep-daily"] = 99
        takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertEqual(len(self.emergency_jobs()), 1)  # still the only pruning while the item is open
        (row,) = [r for r in db.list_takeover(HOST, STORE) if r["kind"] == "prune_job"]
        result = takeover.dismiss(HOST, STORE, row["id"], BY, NOW)
        self.assertTrue(result.ok)
        self.assertFalse(result.emergency_left)
        self.assertEqual(self.emergency_jobs(), [])
        self.assertEqual(db.list_takeover(HOST, STORE), [])

    def test_a_hand_back_whose_only_skips_are_gone_removes_the_emergency_job(self) -> None:
        self.with_emergency()
        self.jobs()
        self.assertTrue(self.take().ok)
        del self.fake.jobs["prune"]["daily-prune"]
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertEqual([why for _i, why in back.skipped], ["gone"])
        self.assertEqual(self.emergency_jobs(), [])
        self.assertFalse(back.emergency_left)

    def test_an_emergency_job_that_cannot_be_removed_is_reported(self) -> None:
        self.with_emergency()
        self.jobs()
        self.assertTrue(self.take().ok)
        (jid,) = self.emergency_jobs()
        self.fake.deny(f"/config/prune/{jid}", method="DELETE")
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertTrue(back.emergency_left)
        (audit,) = self.audits("conductor.hand_back")
        self.assertIn("emergency prune job NOT removed", audit["new_value"])

    def test_dismiss_refuses_anything_but_a_changed_item_of_an_inactive_datastore(self) -> None:
        self.with_emergency()
        self.jobs()
        self.assertTrue(self.take().ok)  # active: open prune/verify/gc rows (unchanged) and an emergency row
        rows = {r["kind"]: r for r in db.list_takeover(HOST, STORE)}
        for row in rows.values():
            self.assertEqual(takeover.dismiss(HOST, STORE, row["id"], BY, NOW).reason, "refused", row["kind"])
        # Handed back with one item changed: the datastore is not active any more.
        self.fake.jobs["prune"]["daily-prune"]["keep-daily"] = 99
        self.fake.deny("/config/verify/", method="PUT")  # the verify job stays open, unchanged (failed restore)
        takeover.hand_back(HOST, STORE, BY, NOW)
        still = {r["kind"]: r for r in db.list_takeover(HOST, STORE)}
        self.assertFalse(takeover.dismiss(HOST, STORE, still["verify_job"]["id"], BY, NOW).ok)  # not "changed"
        self.assertFalse(takeover.dismiss(HOST, STORE, still["emergency_prune"]["id"], BY, NOW).ok)
        self.assertFalse(takeover.dismiss(HOST, "nas-b", still["prune_job"]["id"], BY, NOW).ok)
        self.assertEqual(self.audits("conductor.takeover_dismiss"), [])
        self.assertTrue(takeover.dismiss(HOST, STORE, still["prune_job"]["id"], BY, NOW).ok)
        self.assertEqual(len(self.emergency_jobs()), 1)  # the verify job is still open: the job stays

    def test_a_schedule_set_to_another_value_is_reported_as_changed_not_as_off(self) -> None:
        from app.i18n import set_language
        from app.services.conductor import takeover_view

        set_language("de")
        self.jobs()
        self.assertTrue(self.take().ok)
        self.fake.datastores[STORE]["gc-schedule"] = "sun 4:00"
        self.fake.jobs["verify"]["v-1234abcd-0001"]["schedule"] = "mon 2:00"
        takeover.hand_back(HOST, STORE, BY, NOW)
        state = takeover_view.dialog_state(db.get_conductor_datastore(HOST, STORE), db.list_takeover(HOST, STORE))
        texts = [i["text"] for i in state["still_off"]]
        self.assertIn("GC-Zeitplan wurde am PBS geändert (jetzt: sun 4:00, gemerkt: daily) – bitte prüfen.", texts)
        self.assertIn(
            "Verify-Job v-1234abcd-0001: Zeitplan wurde am PBS geändert (jetzt: mon 2:00, gemerkt: sat 1:00) – bitte prüfen.",
            texts,
        )
        self.assertEqual(state["undo"], [])  # the hand-back hint is not shown for them

    # --- task 9c: PVE prunes by itself ---

    def pve_storage(self, text: str = "keep-last=3") -> None:
        from app.services import proxmox

        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-x", "type": "pbs", "prune-backups": text}])
        )
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-x", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "",
              "pbs_id": self.conn["id"]}],
        )  # fmt: skip

    def test_pve_pruning_into_the_datastore_refuses_unless_confirmed_per_row(self) -> None:
        self.pve_storage()
        result = self.take()
        (row,) = [c for c in result.refused if c.key.startswith("ds_pve:")]
        self.assertIn("PVE prunt hier selbst: pve-berlin · Storage pbs-x · letzte 3", row.title)
        self.assertEqual(row.confirm, f"pve:{self.cid}:storage:pbs-x")
        self.assertEqual(self.writes(), [])
        result = self.take(confirmed=[row.confirm])
        self.assertTrue(result.ok, result)
        (audit,) = self.audits("conductor.activate")
        self.assertIn(f"pve:{self.cid}:storage:pbs-x", audit["new_value"])

    def test_an_unknown_storage_retention_blocks_until_confirmed(self) -> None:
        from app.services import proxmox

        db.replace_pve_storages(
            self.cid, proxmox.pve_storages([{"storage": "pbs-x", "type": "pbs"}], {"pbs-x": proxmox.RETENTION_UNKNOWN})
        )
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-x", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "",
              "pbs_id": self.conn["id"]}],
        )  # fmt: skip
        (row,) = [c for c in self.take().refused if c.key.startswith("ds_pve:")]
        self.assertIsNone(row.ok)
        self.assertIn("kann nicht festgestellt werden", row.title)
        self.assertTrue(self.take(confirmed=[row.confirm]).ok)

    def test_the_preview_names_pves_rule_per_namespace(self) -> None:
        from app.i18n import set_language
        from app.services.conductor import takeover_view

        set_language("de")
        self.pve_storage("keep-daily=7")
        view = takeover_view.preview_of(readiness.datastore_inspection(HOST, STORE, now=NOW), "x")
        (root,) = [n for n in view["namespaces"] if n["ns"] == "(Wurzel)"]
        self.assertEqual(root["pve"], ["Storage pbs-x: tägliche 7"])
        self.assertEqual(root["pve_adopt"], {"keep-daily": 7})
        (row,) = [r for r in view["rows"] if r["key"].startswith("ds_pve:")]
        self.assertEqual(
            row["confirm_label"], "PVE prunt weiter selbst – Backup Sentinels Aufbewahrung gilt dort nur zusätzlich."
        )

    def test_identical_pve_rules_can_be_adopted_different_ones_cannot(self) -> None:
        from app.i18n import set_language
        from app.services import proxmox
        from app.services.conductor import takeover_view

        set_language("de")

        def preview(second: str) -> dict:
            db.replace_pve_storages(
                self.cid,
                proxmox.pve_storages([
                    {"storage": "pbs-x", "type": "pbs", "prune-backups": "keep-daily=7"},
                    {"storage": "pbs-y", "type": "pbs", "prune-backups": second},
                ]),
            )  # fmt: skip
            db.replace_pve_pbs_targets(
                self.cid,
                [{"storage_id": sid, "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "",
                  "pbs_id": self.conn["id"]} for sid in ("pbs-x", "pbs-y")],
            )  # fmt: skip
            readiness.reset()
            view = takeover_view.preview_of(readiness.datastore_inspection(HOST, STORE, now=NOW), "x")
            return next(n for n in view["namespaces"] if n["ns"] == "(Wurzel)")

        same = preview("keep-daily=7")
        self.assertEqual((same["pve_adopt"], same["pve_differs"]), ({"keep-daily": 7}, False))
        self.assertTrue(same["pve_said"][0].startswith("Bei täglichen Sicherungen (Schätzung) behält PVE allein 7"))
        other = preview("keep-last=2")
        self.assertEqual((other["pve_adopt"], other["pve_differs"]), (None, True))

    def test_the_preview_says_a_sub_namespace_follows_its_root(self) -> None:
        from app.i18n import set_language
        from app.services.conductor import takeover_view

        set_language("de")
        self.addCleanup(set_language, "de")
        self.pull_root()
        view = takeover_view.preview_of(readiness.datastore_inspection(HOST, STORE, now=NOW), "x")
        sub = next(n for n in view["namespaces"] if n["ns"] == "offsite/site-a")
        self.assertEqual([(s["label"], s["keep"]) for s in sub["sentinel"]], [("Offsite-Kopien", "folgt offsite")])

    def test_a_weekly_cadence_falling_to_a_stricter_default_is_refused(self) -> None:
        self.fake.add_job("prune", "all", store=STORE, schedule="daily", **{"keep-daily": 30})
        db.set_conductor_namespace(HOST, STORE, "", {"keep-daily": 30}, None)  # weekly guests: built-in 5w + 6m
        self.assertEqual([c.key for c in self.take().refused], ["ds_retention:"])

    def test_a_disabled_job_is_not_adopted(self) -> None:
        self.fake.add_job("prune", "off", store=STORE, schedule="daily", disable=True, **{"keep-last": 1})
        self.assertTrue(self.take().ok)
        row = db.get_conductor_namespace(HOST, STORE, "")
        self.assertEqual((row["retention_daily"], row["no_prune"]), (None, True))

    def test_the_remembered_original_is_read_right_before_it_is_remembered(self) -> None:
        self.jobs()
        real = readiness.datastore_inspection

        def stale(*args, **kwargs):
            found = real(*args, **kwargs)
            self.fake.jobs["prune"]["daily-prune"]["keep-daily"] = 21  # edited after the checklist was read
            return found

        with mock.patch.object(readiness, "datastore_inspection", side_effect=stale):
            self.assertTrue(self.take().ok)
        self.assertEqual(db.list_takeover(HOST, STORE)[0]["original"]["keep-daily"], 21)

    def test_a_second_concurrent_switch_is_refused_as_busy(self) -> None:
        with takeover.switching(HOST, STORE) as mine:
            self.assertTrue(mine)
            result = self.take()
            self.assertTrue(result.busy)
            self.assertTrue(takeover.hand_back(HOST, STORE, BY, NOW).busy)
        self.assertEqual(self.writes(), [])
        self.assertTrue(self.take().ok)

    def test_jobs_sentinel_disabled_are_not_listed_as_already_off(self) -> None:
        self.jobs()
        self.fake.deny("/config/verify/", method="PUT")
        self.assertFalse(self.take().ok)
        insp = readiness.datastore_inspection(HOST, STORE, now=NOW)
        self.assertNotIn(("prune", "daily-prune"), insp.left_off)

    def test_guest_overrides_stricter_than_today_are_named(self) -> None:
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns="a")
        self.fake.add_job("prune", "all", store=STORE, schedule="daily", **{"keep-daily": 30})
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', 100, 'vm100',"
                " 'daily') RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            conn.commit()
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-a", "server": HOST, "fingerprint": "x", "datastore": STORE, "namespace": "a"}],
        )
        db.set_conductor_cluster(self.cid, default_storage="pbs-a")
        db.upsert_guest_conductor(vm_id, c_retention={"keep-last": 1})
        (plan,) = [p for p in readiness.datastore_inspection(HOST, STORE, now=NOW).namespaces if p.ns == "a"]
        self.assertEqual(len(plan.strict_guests), 1)
        self.assertIn("vm100", plan.strict_guests[0])

    def test_a_guests_own_offsite_retention_counts_in_the_namespace_its_copy_lands_in(self) -> None:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind) VALUES (%s, 'node-a', 100, 'vm100',"
                " 'daily') RETURNING id",
                (self.cid,),
            )
            vm_id = cur.fetchone()["id"]
            conn.commit()
        db.replace_pve_pbs_targets(
            self.cid,
            [{"storage_id": "pbs-src", "server": "pbs-src.example.de", "fingerprint": "x", "datastore": "src",
              "namespace": ""}],
        )  # fmt: skip
        rid = db.upsert_conductor_route(
            src_host="pbs-src.example.de", src_store="src", src_ns="", dst_host=HOST, dst_store=STORE, dst_ns="a",
            remote_name="r",
        )  # fmt: skip
        db.set_conductor_cluster(self.cid, default_storage="pbs-src", default_offsite_route=rid)
        db.upsert_guest_conductor(vm_id, c_retention={"keep-last": 9}, c_retention_offsite={"keep-last": 1})
        found = readiness._guest_places(HOST, STORE)
        self.assertEqual(found.overrides, {"a": [("vm100 (100)", {"keep-last": 1})]})  # the copy's, not the target's
        self.assertEqual(found.direct, set())

    def test_hand_back_never_aborts_a_gc(self) -> None:
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1))
        self.assertTrue(self.take().ok)
        gc = pbs_write.start_gc(self.conn, STORE)
        verify = pbs_write.start_verify(self.conn, STORE, "", "vm/100", ignore_verified=False,
                                        outdated_after_days=None, read_threads=None)  # fmt: skip
        for kind, upid in (("gc", gc), ("verify", verify)):
            db.record_own_task(pbs_host=HOST, store=STORE, grp="vm/100" if kind == "verify" else "", kind=kind,
                               upid=upid, started_at=NOW, pbs_connection_id=self.conn["id"])  # fmt: skip
        self.fake.calls.clear()
        back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertEqual(back.aborted, [verify])
        deletes = [p for m, p, _d in self.fake.calls if m == "DELETE" and p.startswith("/nodes/")]  # task aborts
        self.assertEqual(len(deletes), 1)
        self.assertNotIn("garbage_collection", deletes[0])
        own = {r["kind"]: r for r in db.open_own_tasks()}
        self.assertEqual(own["verify"]["detail"], takeover.HAND_BACK_DETAIL)
        self.assertEqual(own["gc"]["detail"] or "", "")
        # The mode went to dry run BEFORE anything else (nothing new starts while restoring).
        self.assertEqual(self.mode(), "dry_run")

    def test_take_and_hand_back_call_the_emergency_hooks(self) -> None:
        with mock.patch.object(emergency, "ensure") as ensure, mock.patch.object(emergency, "remove") as remove:
            self.assertTrue(self.take().ok)
            ensure.assert_called_once_with(HOST, STORE, NOW)
            remove.assert_not_called()
            takeover.hand_back(HOST, STORE, BY, NOW)
            remove.assert_called_once_with(HOST, STORE)

    def test_ensure_runs_after_the_switch_to_active_and_a_failure_is_reported(self) -> None:
        modes = []

        def ensure(*_args):
            modes.append(self.mode())
            return False

        with mock.patch.object(emergency, "ensure", side_effect=ensure):
            result = self.take()
        self.assertEqual(modes, ["active"])  # assessed as an active datastore
        self.assertTrue(result.ok)
        self.assertTrue(result.emergency_pending)
        self.assertEqual(self.mode(), "active")
        from app.services.conductor import takeover_view

        notice = takeover_view.notice({"takeover": "ok_emergency_later", "ds": f"{HOST}/{STORE}"})
        self.assertTrue(notice["ok"])
        self.assertIn("nächsten Lauf", notice["msg"])

    def test_a_removal_that_reports_failure_leaves_the_emergency_job(self) -> None:
        self.assertTrue(self.take().ok)
        with mock.patch.object(emergency, "remove", return_value=False):
            back = takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertTrue(back.emergency_left)

    def test_the_dialog_says_the_emergency_job_is_still_being_removed(self) -> None:
        from app.services.conductor import takeover_view

        rows = [{"id": 1, "kind": "emergency_prune", "job_id": "bs-emg-1", "original": {"ns": ""}}]
        state = takeover_view.dialog_state({"mode": "dry_run"}, rows)
        self.assertTrue(state["emergency_removing"])
        self.assertFalse(takeover_view.dialog_state({"mode": "active"}, rows)["emergency_removing"])
        duty = [*rows, {"id": 2, "kind": "prune_job", "job_id": "p", "original": {"schedule": "daily"}}]
        self.assertFalse(takeover_view.dialog_state({"mode": "dry_run"}, duty)["emergency_removing"])

    def test_take_creates_the_emergency_prune_jobs_and_hand_back_removes_them(self) -> None:
        self.jobs()
        self.fake.add_snapshot(STORE, "vm", "100", NOW - timedelta(days=1), ns="a")
        db.replace_pbs_snapshots(
            self.conn["id"],
            {(STORE, "a"): [{"backup_type": "vm", "backup_id": "100", "backup_time": int(NOW.timestamp()) - 86400}]},
        )
        self.assertTrue(self.take().ok)
        emergency_id = emergency.job_id(STORE, "a")
        job = self.fake.jobs["prune"][emergency_id]
        self.assertEqual((job["ns"], job["max-depth"], job["comment"]), ("a", 0, emergency.COMMENT))
        self.assertIs(self.fake.jobs["prune"]["daily-prune"]["disable"], True)  # the old one stays, disabled
        takeover.hand_back(HOST, STORE, BY, NOW)
        self.assertNotIn(emergency_id, self.fake.jobs["prune"])
        self.assertIn("daily-prune", self.fake.jobs["prune"])
        self.assertEqual(db.list_takeover(HOST, STORE), [])
