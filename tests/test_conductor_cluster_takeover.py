"""A cluster switched to active through the checked takeover, and handed back (stage 3). The coverage is pure; the
rest runs against the fake PVE and the database (gated: TRUNCATEs tables)."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from app.services.conductor import cluster_takeover as ct
from app.services.conductor.settings import GuestPlan


def plan(storage, backup=True, cadence="daily"):
    return GuestPlan(backup, storage, cadence, None, "", None, None)


GUESTS = [{"vmid": v, "name": f"g{v}"} for v in (100, 101, 102, 103)]
ALL = {100, 101, 102, 103}


class CoverageTests(unittest.TestCase):
    def test_coverage_lists_the_second_target_of_a_guest_in_two_all_jobs(self) -> None:
        # layout (a) seen live: two "all + exclude" jobs to two storages, different exclude lists
        jobs = [{"id": "backup-a", "storage": "pbs-a", "all": 1, "exclude": "103", "enabled": 1},
                {"id": "backup-b", "storage": "pbs-b", "all": 1, "exclude": "100", "enabled": 1}]  # fmt: skip
        plans = {100: plan("pbs-a"), 101: plan("pbs-a"), 102: plan("pbs-b"), 103: plan("pbs-b")}
        cov = ct.coverage_of(jobs, GUESTS, plans, ALL)
        self.assertEqual([(d.vmid, d.storage, d.reason) for d in cov.dropped],
                         [(101, "pbs-b", "second_target"), (102, "pbs-a", "second_target")])  # fmt: skip
        self.assertEqual([d.token for d in cov.dropped], ["101@pbs-b", "102@pbs-a"])
        self.assertEqual([g.storage for g in cov.targets], ["pbs-a", "pbs-a", "pbs-b", "pbs-b"])

    def test_a_partition_over_two_storages_drops_nothing(self) -> None:
        # layout (b): one "all + exclude" job and one vmid job listing exactly the excluded ids
        jobs = [{"id": "a", "storage": "pbs-a", "all": 1, "exclude": "102,103", "enabled": 1},
                {"id": "b", "storage": "pbs-b", "vmid": "102,103", "enabled": 1}]  # fmt: skip
        plans = {100: plan("pbs-a"), 101: plan("pbs-a"), 102: plan("pbs-b"), 103: plan("pbs-b")}
        self.assertEqual(ct.coverage_of(jobs, GUESTS, plans, ALL).dropped, [])

    def test_a_guest_set_to_none_in_a_job_is_dropped_as_no_backup(self) -> None:
        jobs = [{"id": "a", "storage": "pbs-a", "all": 1, "enabled": 1},
                {"id": "off", "storage": "pbs-b", "vmid": "100", "enabled": 0}]  # fmt: skip
        plans = {100: plan(None, backup=False), 101: plan("pbs-a"), 102: plan("pbs-a"), 103: plan("pbs-a")}
        cov = ct.coverage_of(jobs, GUESTS, plans, ALL)
        self.assertEqual([(d.vmid, d.reason) for d in cov.dropped], [(100, "no_backup")])  # a disabled job: nothing

    def test_changed_ignores_next_run_enabled_and_digest(self) -> None:
        original = {"id": "a", "schedule": "21:00", "enabled": 1, "next-run": 5, "fleecing": {"enabled": 1}}
        self.assertEqual(ct.changed(original, {**original, "enabled": 0, "next-run": 9, "digest": "x"}), [])
        self.assertEqual(ct.changed(original, {**original, "fleecing": {"enabled": 0}}), ["fleecing"])
        self.assertEqual(ct.changed(original, {**original, "schedule": "22:00"}), ["schedule"])


if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import pytest
from fake_pve import FakePve

from app import db
from app.services.conductor import emergency_backup, readiness
from app.services.conductor.readiness import Check

HOST = "pve-berlin.example.com"
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
BY = "alice@example.com"


def setUpModule() -> None:
    db.init_db()


class TakeCase(unittest.TestCase):
    def setUp(self) -> None:
        emergency_backup.reset()
        readiness.reset()
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("TRUNCATE clusters, conductor_tasks, conductor_switches, conductor_takeover, conductor_cluster"
                        " RESTART IDENTITY CASCADE")  # fmt: skip
            cur.execute("SELECT COALESCE(max(id), 0) AS m FROM settings_audit_log")
            self.audit_floor = cur.fetchone()["m"]
            conn.commit()
        db.create_cluster("pve-berlin", "pve-berlin", f"https://{HOST}:8006", "secret")
        db.finalize_cluster_registration({"cluster_slug": "pve-berlin", "api_user": "backup-sentinel@pve",
                                          "token_id": "sentinel", "token_secret": "s", "fingerprint": ""})  # fmt: skip
        self.cid = db.get_cluster_by_slug("pve-berlin")["id"]
        db.sync_cluster_inventory(self.cid, [{"name": "pve-node-1", "status": "online"}],
                                  [{"node_name": "pve-node-1", "vmid": v, "name": f"g{v}", "backup_kind": "daily",
                                    "last_backup_at": None} for v in (100, 101, 102)])  # fmt: skip
        db.replace_pve_pbs_targets(self.cid, [{"storage_id": s, "server": "pbs-frankfurt.example.com",
                                               "fingerprint": "", "datastore": d, "namespace": "", "pbs_id": None}
                                              for s, d in (("pbs-a", "nas-x1-volume1"), ("pbs-b", "nas-x1-volume2"))])  # fmt: skip
        db.set_conductor_cluster(self.cid, mode="dry_run", default_storage="pbs-a")
        self.mp = pytest.MonkeyPatch()
        self.addCleanup(self.mp.undo)
        self.fake = FakePve(HOST)
        self.fake.add_node("pve-node-1", version="9.2.18")
        self.fake.add_job("backup-a", storage="pbs-a", schedule="21:00", all="1", comment="nightly",
                          **{"notes-template": "{{guestname}}"})  # fmt: skip
        self.fake.add_job("backup-b", storage="pbs-b", schedule="3:00", vmid="101", comment="second")
        self.fake.patch(self.mp)
        self.refusals: list[Check] = []
        self.mp.setattr(ct, "gate", lambda cid: list(self.refusals))
        self.mp.setattr(ct, "owner_warnings", lambda cid, cov=None: [])

    def take(self, confirmed=("101@pbs-b",)):
        return ct.take(self.cid, BY, NOW, confirmed=confirmed)

    def mode(self) -> str:
        return db.get_conductor_cluster(self.cid)["mode"]

    def job_writes(self) -> list:
        return [c for c in self.fake.writes() if c[1].startswith("/cluster/backup/backup-")]

    def audits(self, event: str) -> list[str]:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT new_value AS details FROM settings_audit_log WHERE key = %s AND id > %s ORDER BY id",
                (event, self.audit_floor),
            )
            return [r["details"] for r in cur.fetchall()]


class Take(TakeCase):
    def test_take_disables_every_enabled_job_none_left_running(self) -> None:
        result = self.take()
        self.assertTrue(result.done, result)
        self.assertEqual(sorted(result.disabled), ["backup-a", "backup-b"])
        self.assertEqual({j: self.fake.jobs[j]["enabled"] for j in ("backup-a", "backup-b")}, {"backup-a": "0",
                                                                                                "backup-b": "0"})  # fmt: skip
        self.assertEqual(self.mode(), "active")
        self.assertEqual(db.get_conductor_cluster(self.cid)["active_since"], NOW)
        (audit,) = self.audits("conductor.cluster_activate")
        self.assertIn("dry_run -> active", audit)
        self.assertIn("101@pbs-b", audit)

    def test_take_refuses_while_a_target_is_undecided(self) -> None:
        self.refusals = [Check("target_conflicts", False, "One target per guest", "1 guest", "decide")]
        result = self.take()
        self.assertFalse(result.done)
        self.assertEqual([c.kind for c in result.refused], ["target_conflicts"])
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(self.mode(), "dry_run")

    def test_take_refuses_on_a_missing_right_or_a_keep_limit(self) -> None:
        for kind in ("pve_rights", "storage_keep"):
            self.refusals = [Check(kind, False, kind, "", "")]
            self.assertFalse(self.take().done)
        self.assertEqual(self.fake.writes(), [])

    def test_take_refuses_an_unconfirmed_dropped_pair(self) -> None:
        result = self.take(confirmed=())
        self.assertEqual([c.key for c in result.refused], ["dropped:101@pbs-b"])
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(self.mode(), "dry_run")

    def test_a_pair_new_since_the_preview_refuses(self) -> None:
        self.fake.jobs["backup-b"]["vmid"] = "101,102"  # a guest added to the job after the preview
        result = self.take(confirmed=("101@pbs-b",))
        self.assertEqual([c.key for c in result.refused], ["dropped:102@pbs-b"])
        self.assertEqual(self.fake.writes(), [])

    def test_take_creates_emergency_jobs_before_disabling_anything(self) -> None:
        self.take()
        kinds = [("emergency" if c[1] == "/cluster/backup" else "disable") for c in self.fake.writes()]
        self.assertEqual(kinds, ["emergency", "disable", "disable"])  # every guest goes to pbs-a daily: one job

    def test_take_remembers_each_job_before_disabling_it(self) -> None:
        seen = []

        def look(method, path, params):
            if method == "PUT" and path.startswith("/cluster/backup/backup-"):
                rows = db.list_cluster_takeover(self.cid, kind="pve_backup_job")
                seen.append((path.rsplit("/", 1)[1], [r["job_id"] for r in rows]))

        self.fake.before.append(look)
        self.take()
        self.assertEqual(seen, [("backup-a", ["backup-a"]), ("backup-b", ["backup-a", "backup-b"])])
        original = db.list_cluster_takeover(self.cid, kind="pve_backup_job")[0]["original"]
        self.assertEqual((original["enabled"], original["notes-template"]), (1, "{{guestname}}"))

    def test_take_stops_when_an_emergency_job_cannot_be_created(self) -> None:
        self.fake.permissions["/"] = {"Sys.Audit": 1}  # no Sys.Modify: PVE refuses the create
        result = self.take()
        self.assertFalse(result.done)
        self.assertIn("emergency", result.error.lower() + "emergency")
        self.assertEqual(self.job_writes(), [])
        self.assertEqual(self.mode(), "dry_run")

    def test_take_failing_half_way_is_undone(self) -> None:
        self.fake.deny("/cluster/backup/backup-b", "PUT")
        result = self.take()
        self.assertFalse(result.done)
        self.assertEqual(self.mode(), "dry_run")
        self.assertEqual(str(self.fake.jobs["backup-a"]["enabled"]), "1")  # switched on again at once
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="pve_backup_job"), [])

    def test_take_only_from_dry_run(self) -> None:
        db.set_conductor_cluster(self.cid, mode="off")
        self.assertEqual([c.key for c in self.take().refused], ["mode"])
        self.assertEqual(self.fake.writes(), [])


class HandBack(TakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(self.take().done)
        self.fake.calls.clear()

    def test_hand_back_sets_dry_run_first_then_restores_exactly(self) -> None:
        modes = []
        self.fake.before.append(lambda m, p, params: modes.append(self.mode()) if m == "PUT" else None)
        result = ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        self.assertTrue(result.done, result)
        self.assertEqual(sorted(result.restored), ["backup-a", "backup-b"])
        self.assertEqual(set(modes), {"dry_run"})
        self.assertEqual([c[2] for c in self.job_writes()], [{"enabled": "1"}, {"enabled": "1"}])
        self.assertEqual(self.fake.jobs["backup-a"]["comment"], "nightly")
        self.assertFalse(any(j.startswith("bs-emg-") for j in self.fake.jobs))  # emergency jobs removed
        self.assertIn("active -> dry_run", self.audits("conductor.cluster_hand_back")[0])

    def test_hand_back_skips_a_changed_job_and_keeps_the_emergency_jobs(self) -> None:
        self.fake.jobs["backup-a"]["schedule"] = "22:00"  # a human changed it meanwhile
        with self.assertLogs(ct.logger, "WARNING"):
            result = ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        self.assertEqual(result.restored, ["backup-b"])
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("schedule", result.skipped[0])
        self.assertEqual(str(self.fake.jobs["backup-a"]["enabled"]), "0")  # not touched
        self.assertTrue(any(j.startswith("bs-emg-") for j in self.fake.jobs))
        (row,) = db.list_cluster_takeover(self.cid, kind="pve_backup_job")
        self.assertIn("changed", row["original"]["skipped"])

    def test_hand_back_closes_a_job_that_is_gone(self) -> None:
        del self.fake.jobs["backup-b"]
        result = ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        self.assertEqual(result.restored, ["backup-a"])
        self.assertEqual(result.skipped, ["backup-b: gone"])
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="pve_backup_job"), [])

    def test_hand_back_never_enables_a_job_that_a_human_enabled_or_that_was_off_before(self) -> None:
        self.fake.jobs["backup-b"]["enabled"] = "1"  # switched on by someone else meanwhile
        result = ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        self.assertEqual(result.restored, ["backup-a"])
        self.assertIn("switched on by someone else", result.skipped[0])
        self.assertEqual(len([c for c in self.job_writes() if c[1].endswith("backup-b")]), 0)


class CoverageLive(TakeCase):
    def test_coverage_and_preview_read_the_jobs_live(self) -> None:
        self.mp.setattr(readiness, "check_cluster", lambda cid, fresh=False: [])
        pv = ct.preview(self.cid)
        self.assertEqual([j["id"] for j in pv.to_disable], ["backup-a", "backup-b"])
        self.assertEqual([d.token for d in pv.coverage.dropped], ["101@pbs-b"])
        self.assertEqual(len(pv.emergency), 1)
        self.assertEqual(self.fake.writes(), [])
        with mock.patch.object(ct.pve_tasks, "backup_jobs", side_effect=ct.APIError("down")):
            self.assertEqual(ct.preview(self.cid).error, "down")
