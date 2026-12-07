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
        db.delete_settings([k for k in db.get_settings_dict("conductor_backup.") if k.startswith("conductor_backup.")])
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
    def test_an_unconfirmed_change_refuses(self) -> None:
        self.fake.jobs["backup-a"]["exclude"] = "102"  # 102 is no longer in any job: new in Backup Sentinel's backups
        result = self.take()
        self.assertEqual([c.key for c in result.refused], ["changed:new:102:>daily"])
        self.assertEqual(self.fake.writes(), [])
        self.assertTrue(self.take(confirmed=("101@pbs-b", "new:102:>daily")).done)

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
    def test_a_changed_job_switched_on_again_is_closed(self) -> None:
        self.fake.jobs["backup-a"]["schedule"] = "22:00"
        self.fake.jobs["backup-a"]["enabled"] = "1"
        result = ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        self.assertIn("backup-a (on, changed by someone)", result.restored)
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="pve_backup_job"), [])

    def test_a_changed_job_still_off_can_be_switched_on_or_dismissed(self) -> None:
        self.fake.jobs["backup-a"]["schedule"] = "22:00"  # changed while off
        ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        (item,) = ct.page_view(self.cid, NOW)["items"]
        self.assertEqual(ct.resolve_item(self.cid, item["id"], "enable", BY, NOW), "")
        self.assertEqual(str(self.fake.jobs["backup-a"]["enabled"]), "1")
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="pve_backup_job"), [])
        self.assertTrue(ct.page_view(self.cid, NOW)["can_take"])
        self.assertIn("backup-a: enable", self.audits("conductor.cluster_hand_back_item")[0])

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

    def test_a_job_a_human_switched_on_again_is_closed_not_left_open(self) -> None:
        self.fake.jobs["backup-b"]["enabled"] = "1"  # switched on by someone else meanwhile, unchanged
        result = ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        self.assertEqual(sorted(result.restored), ["backup-a", "backup-b (already on)"])
        self.assertEqual(result.skipped, [])
        self.assertEqual(len([c for c in self.job_writes() if c[1].endswith("backup-b")]), 0)  # nothing sent to it
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="pve_backup_job"), [])  # not stuck
        self.assertTrue(ct.page_view(self.cid, NOW)["can_take"])
        self.assertFalse(any(j.startswith("bs-emg-") for j in self.fake.jobs))


class NoReturn(TakeCase):
    """The button "Kein Zurück": the hand-back of an active cluster is closed for good; the remembered PVE jobs
    are discarded (they stay off in PVE) and the emergency jobs are Backup Sentinel's own."""

    def test_only_an_active_cluster_can_be_closed(self) -> None:
        self.assertFalse(ct.no_return(self.cid, BY, NOW))
        self.assertIsNone(db.get_conductor_cluster(self.cid).get("no_return_at"))

    def test_closed_means_no_hand_back_and_nothing_written(self) -> None:
        self.assertTrue(self.take().done)
        view = ct.page_view(self.cid, NOW)
        self.assertTrue(view["can_hand_back"] and view["can_no_return"])
        self.assertIsNone(view["no_return"])
        self.assertTrue(db.list_cluster_takeover(self.cid, kind="pve_backup_job"))
        emergency = db.list_cluster_takeover(self.cid, kind="emergency_backup")
        self.fake.calls.clear()
        self.assertTrue(ct.no_return(self.cid, BY, NOW + timedelta(hours=1)))
        self.assertEqual(self.fake.writes(), [])  # nothing is switched on again
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="pve_backup_job"), [])  # discarded
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="emergency_backup"), emergency)  # they stay
        view = ct.page_view(self.cid, NOW + timedelta(hours=2))
        self.assertFalse(view["can_hand_back"] or view["can_no_return"] or view["can_take"])
        self.assertEqual(view["no_return"], {"at": NOW + timedelta(hours=1), "by": BY})
        result = ct.hand_back(self.cid, BY, NOW + timedelta(hours=3))
        self.assertEqual((result.done, result.error), (False, "no_return"))
        self.assertEqual(self.mode(), "active")
        self.assertEqual(self.fake.writes(), [])
        self.assertFalse(ct.no_return(self.cid, BY, NOW + timedelta(hours=4)))  # once
        self.assertEqual(len(self.audits("conductor.cluster_no_return")), 1)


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


class GateAllowList(unittest.TestCase):
    """The cluster's activation blocks only on what Backup Sentinel's own backups need."""

    def rows(self, *checks):
        return [c.key for c in ct.gate_of(checks)]

    def test_rows_that_do_not_concern_the_backups_never_refuse(self) -> None:
        self.assertEqual(self.rows(
            Check("pbs_rights:pbs-frankfurt.example.com", False, "PBS rights", "missing Remote.Read on /remote", ""),
            Check("pbs_rights:pbs-hamburg.example.com", False, "PBS rights", "missing Datastore.Modify", ""),
            Check("offsite:3", None, "Offsite A -> B", "unknown", ""),
            Check("storage_keep", False, "PVE storages without keep limit", "pbs-x (keep-daily=7)", ""),
            Check("foreign_duties:x", False, "duties", "", ""),
            Check("versions:pbs-frankfurt.example.com", False, "PBS version", "", ""),
            Check("verify_ready", None, "verify", "", ""),
            Check("pve_rights", False, "PVE rights (stage 2)", "missing Datastore.Allocate on /storage/pbs-x", ""),
        ), [])  # fmt: skip

    def test_what_the_backups_need_refuses(self) -> None:
        self.assertEqual(self.rows(
            Check("backup_rights", False, "PVE rights", "missing VM.Backup on /vms", ""),
            Check("target_conflicts", False, "One target", "1", ""),
            Check("pve_running", False, "Running backups", "pve-node-2 unreadable", ""),
            Check("versions:pve", False, "PVE version", "", ""),
            Check("target_keep:pbs-a", False, "Target keep", "keep-daily=7", ""),
            Check("target_pbs:pbs-frankfurt.example.com", False, "Target PBS", "down", ""),
            Check("cluster_jobs:list", None, "jobs", "note", "", info=True),  # a note never refuses
        ), ["backup_rights", "target_conflicts", "pve_running", "versions:pve", "target_keep:pbs-a",
            "target_pbs:pbs-frankfurt.example.com"])  # fmt: skip

    def test_a_new_kind_defaults_to_not_blocking(self) -> None:
        self.assertEqual(self.rows(Check("some_new_check", False, "new", "", "")), [])

    def test_the_preview_groups_the_rows(self) -> None:
        groups = ct.row_groups([Check("backup_rights", True, "PVE rights", "ok", ""),
                                Check("offsite:3", False, "Offsite", "", "")])  # fmt: skip
        self.assertEqual([r["title"] for r in groups["needed"]], ["PVE rights"])
        self.assertEqual([r["title"] for r in groups["other"]], ["Offsite"])


class TargetRows(TakeCase):
    """`target_keep` / `target_pbs` look at the guests' target storages only."""

    def ctx(self):
        from types import SimpleNamespace

        return SimpleNamespace(
            cluster=dict(next(c for c in db.list_clusters() if c["id"] == self.cid)),
            mode="dry_run",
            nodes=("pve-node-1",),
        )

    def test_a_node_vzdump_conf_keep_limit_blocks(self) -> None:
        from app.services.conductor import readiness_backup

        self.fake.add_storage("pbs-a", "pbs", **{"prune-backups": "keep-all=1"})
        (row,) = readiness_backup._target_keep(self.ctx(), readiness._Reader())
        self.assertTrue(row.ok)
        self.fake.add_storage("pbs-a", "pbs")  # the storage has none: the node's vzdump.conf applies
        self.fake.nodes["pve-node-1"]["prune-backups"] = "keep-last=5"
        (row,) = readiness_backup._target_keep(self.ctx(), readiness._Reader())
        self.assertFalse(row.ok)
        self.assertIn("keep-last=5 (pve-node-1)", row.detail)

    def test_a_keep_limit_blocks_only_on_a_target_storage(self) -> None:
        from app.services.conductor import readiness_backup

        self.fake.add_storage("pbs-a", "pbs", **{"prune-backups": "keep-daily=7"})
        self.fake.add_storage("pbs-b", "pbs", **{"prune-backups": "keep-last=2"})  # no guest goes there
        rows = readiness_backup._target_keep(self.ctx(), readiness._Reader())
        self.assertEqual([(r.key, r.ok) for r in rows], [("target_keep:pbs-a", False)])
        self.assertIn("PVE", rows[0].fix)
        self.fake.storages["pbs-a"]["prune-backups"] = "keep-all=1"
        rows = readiness_backup._target_keep(self.ctx(), readiness._Reader())
        self.assertEqual([(r.key, r.ok) for r in rows], [("target_keep:pbs-a", True)])


class Why(TakeCase):
    def test_a_refusal_is_audited_and_shown_with_its_reasons(self) -> None:
        self.refusals = [Check("pve_rights", False, "PVE rights", "missing VM.Backup on /vms", "run --conductor")]
        self.assertFalse(self.take().done)
        (audit,) = self.audits("conductor.cluster_activate_refused")
        self.assertIn("missing VM.Backup on /vms", audit)
        view = ct.page_view(self.cid, NOW)
        self.assertEqual(view["refused"]["lines"], ["PVE rights: missing VM.Backup on /vms (run --conductor)"])
        self.refusals = []
        self.assertTrue(self.take().done)
        self.assertIsNone(ct.last_outcome(self.cid))

    def test_an_emergency_failure_is_shown_and_audited(self) -> None:
        self.fake.permissions["/"] = {"Sys.Audit": 1}
        self.take()
        self.assertTrue(ct.page_view(self.cid, NOW)["refused"]["lines"])
        self.assertIn("emergency backup jobs not created", self.audits("conductor.cluster_activate_refused")[0])


class TakeEdges(TakeCase):
    def test_a_disable_of_unknown_outcome_is_undone_too(self) -> None:
        calls = {"n": 0}

        def flaky(method, path, params):  # the second job's PUT goes through, but the answer is lost
            if method == "PUT" and path.endswith("backup-b"):
                calls["n"] += 1
                if calls["n"] == 1:
                    self.fake.jobs["backup-b"]["enabled"] = "0"
                    self.fake.fail_next["PUT"] = ct.APIError("timed out")

        self.fake.before.append(flaky)
        result = self.take()
        self.assertFalse(result.done)
        self.assertEqual({j: str(self.fake.jobs[j]["enabled"]) for j in ("backup-a", "backup-b")},
                         {"backup-a": "1", "backup-b": "1"})  # fmt: skip
        self.assertEqual(self.mode(), "dry_run")

    def test_a_job_switched_off_since_the_preview_is_not_switched_on_at_hand_back(self) -> None:
        self.fake.jobs["backup-b"]["enabled"] = 0  # a human switched it off; the preview showed it on
        self.mp.setattr(
            ct, "to_disable", lambda jobs: [{**j, "enabled": 1} for j in jobs if j["id"].startswith("backup-")]
        )
        self.assertTrue(self.take().done)
        self.assertEqual([r["job_id"] for r in db.list_cluster_takeover(self.cid, kind="pve_backup_job")], ["backup-a"])
        ct.hand_back(self.cid, BY, NOW + timedelta(hours=1))
        self.assertEqual(str(self.fake.jobs["backup-b"]["enabled"]), "0")  # stays off: Backup Sentinel never changed it

    def test_the_emergency_jobs_carry_notes_and_performance_of_the_jobs_taken_over(self) -> None:
        self.fake.jobs["backup-a"]["performance"] = "max-workers=4"
        self.fake.jobs["backup-a"]["notes-template"] = "{{guestname}} on {{node}}"
        self.assertTrue(self.take().done)
        (emg,) = [j for jid, j in self.fake.jobs.items() if jid.startswith("bs-emg-")]
        self.assertEqual((emg["notes-template"], emg["performance"]), ("{{guestname}} on {{node}}", "max-workers=4"))

    def test_after_no_return_the_emergency_jobs_drop_what_they_took_over_but_keep_the_guests_name(self) -> None:
        from app.services.conductor import emergency_backup

        self.fake.jobs["backup-a"]["performance"] = "max-workers=4"
        self.fake.jobs["backup-a"]["notes-template"] = "{{guestname}} on {{node}}"
        self.assertTrue(self.take().done)
        self.assertTrue(ct.no_return(self.cid, BY, NOW + timedelta(minutes=1)))
        emergency_backup.ensure(self.cid, NOW + timedelta(minutes=2))
        (emg,) = [j for jid, j in self.fake.jobs.items() if jid.startswith("bs-emg-")]
        self.assertEqual(emg["notes-template"], "{{guestname}}")  # never without the guest's name (v4.20.1)
        self.assertNotIn("performance", emg)
        self.assertEqual(str(emg["enabled"]), "1")

    def test_the_schedule_moves_on_even_when_pve_refuses_another_change_of_the_job(self) -> None:
        # 2026-12-07: PVE refused the notes template on every emergency job; the push ended there each minute,
        # the schedule stayed where the day had put it, and every job fired.
        from app.services.conductor import emergency_backup

        self.assertTrue(self.take().done)
        self.assertTrue(ct.no_return(self.cid, BY, NOW + timedelta(minutes=1)))
        (jid,) = [j for j in self.fake.jobs if j.startswith("bs-emg-")]
        before = self.fake.jobs[jid]["schedule"]
        self.fake.jobs[jid].pop("notes-template", None)

        def refuse(method, path, params):
            if method == "PUT" and path.endswith(jid) and "schedule" not in params:
                raise ct.APIError("HTTP 400: Parameter verification failed.")

        self.fake.before.append(refuse)
        emergency_backup.reset()  # a restarted Backup Sentinel: nothing remembered about what it wrote
        with self.assertLogs(emergency_backup.logger, "WARNING"):
            emergency_backup.ensure(self.cid, NOW + timedelta(days=1, hours=11))  # the next evening
        self.assertNotEqual(self.fake.jobs[jid]["schedule"], before)
        self.assertNotIn("notes-template", self.fake.jobs[jid])  # refused, and nothing else was held up by it

    def test_a_notes_template_is_sent_with_its_storage(self) -> None:
        from app.services.conductor import emergency_backup

        self.assertTrue(self.take().done)
        (jid,) = [j for j in self.fake.jobs if j.startswith("bs-emg-")]
        self.fake.jobs[jid].pop("notes-template", None)  # a job made before v4.20.1
        emergency_backup.ensure(self.cid, NOW + timedelta(minutes=2))
        self.assertEqual(self.fake.jobs[jid]["notes-template"], "{{guestname}}")
        self.assertEqual(str(self.fake.jobs["backup-a"]["enabled"]), "0")  # the former job stays off


class Monitoring(TakeCase):
    def test_an_active_clusters_daily_guest_stays_daily(self) -> None:
        from app.services.proxmox import infer_backup_kind_by_vmid, job_storages_by_vmid
        from app.services.schedule import classify_schedule

        self.assertEqual(classify_schedule("2026-12-07..31 20:30"), "daily")
        self.assertEqual(classify_schedule("fri 2026-12-04..31 20:30"), "weekly")
        own = {"id": "bs-emg-d-0123456789", "comment": emergency_backup.COMMENT, "schedule": "fri 2026-12-04..31 20:30",
               "all": 1, "storage": "pbs-a", "enabled": 1}  # fmt: skip
        vms = [{"vmid": v, "node_name": "pve-node-1", "is_template": False} for v in (100, 101, 102)]
        self.assertEqual(infer_backup_kind_by_vmid(vms, [own]), {})  # Backup Sentinel's own job says nothing
        self.assertEqual(job_storages_by_vmid(vms, [own]), {})
        self.assertFalse(ct.expected_from_conductor(self.cid, vms))  # dry run: as the jobs say
        db.set_conductor_cluster(self.cid, mode="active")
        vm_ids = {r["vmid"]: r["id"] for r in db.list_cluster_guests(self.cid)}
        db.upsert_guest_conductor(vm_ids[101], c_cadence="weekly")
        db.upsert_guest_conductor(vm_ids[102], c_backup="none")
        self.assertTrue(ct.expected_from_conductor(self.cid, vms))
        self.assertEqual({v["vmid"]: (v["backup_kind"], v["backup_storages"]) for v in vms},
                         {100: ("daily", ["pbs-a"]), 101: ("weekly", ["pbs-a"]), 102: ("none", [])})  # fmt: skip


class ChangesTests(unittest.TestCase):
    def test_a_guest_no_job_covers_and_a_cadence_change_are_listed(self) -> None:
        jobs = [{"id": "a", "storage": "pbs-a", "vmid": "100,101", "schedule": "21:00", "enabled": 1},
                {"id": "w", "storage": "pbs-a", "vmid": "102", "schedule": "sat 02:00", "enabled": 1}]  # fmt: skip
        plans = {100: plan("pbs-a"), 101: plan("pbs-a", cadence="weekly"), 102: plan("pbs-a"), 103: plan("pbs-a")}
        cov = ct.coverage_of(jobs, GUESTS, plans, ALL)
        self.assertEqual([(c.vmid, c.kind, c.before, c.after) for c in cov.changes],
                         [(101, "cadence", "daily", "weekly"), (102, "cadence", "weekly", "daily"), (103, "new", "", "daily")])  # fmt: skip
        self.assertEqual(cov.changes[2].token, "new:103:>daily")


class ServerErrors(TakeCase):
    def test_a_5xx_on_a_disable_is_undone(self) -> None:
        def flaky(method, path, params):
            if method == "PUT" and path.endswith("backup-b") and params.get("enabled") == "0":
                self.fake.jobs["backup-b"]["enabled"] = "0"  # PVE did it, the proxy answered 596
                error = ct.APIError("PVE API returned HTTP 596 for PUT: proxy")
                error.status = 596
                self.fake.fail_next["PUT"] = error

        self.fake.before.append(flaky)
        self.assertFalse(self.take().done)
        self.assertEqual(str(self.fake.jobs["backup-b"]["enabled"]), "1")
        self.assertEqual(db.list_cluster_takeover(self.cid, kind="pve_backup_job"), [])


class Rights(TakeCase):
    def test_the_backup_rights_ask_the_targets_only(self) -> None:
        from types import SimpleNamespace

        from app.services.conductor import readiness_backup

        ctx = SimpleNamespace(cluster=dict(next(c for c in db.list_clusters() if c["id"] == self.cid)), mode="dry_run")
        self.fake.permissions["/vms"] = {"VM.Backup": 1}
        self.fake.permissions["/storage"] = {"Datastore.Allocate": 1, "Datastore.AllocateSpace": 1}
        (row,) = readiness_backup._backup_rights(ctx, readiness._Reader())
        self.assertTrue(row.ok, row.detail)
        asked = sorted({c[2].get("path") for c in self.fake.calls if c[1] == "/access/permissions"})
        self.assertEqual(asked, ["/", "/storage/pbs-a", "/vms"])  # pbs-b: no guest's target
        self.fake.permissions["/"] = {"Sys.Audit": 1}
        (row,) = readiness_backup._backup_rights(ctx, readiness._Reader())
        self.assertFalse(row.ok)
        self.assertIn("Sys.Modify", row.detail)


class HourlyChangeTests(unittest.TestCase):
    def test_a_guest_made_hourly_is_a_cadence_change(self) -> None:
        """Stage 3 (D1): no PVE job is hourly - the preview's Takt detection lists daily -> hourly."""
        jobs = [{"id": "a", "storage": "pbs-a", "vmid": "100,101", "schedule": "21:00", "enabled": 1}]
        plans = {100: plan("pbs-a", cadence="hourly"), 101: plan("pbs-a")}
        cov = ct.coverage_of(jobs, [g for g in GUESTS if g["vmid"] in (100, 101)], plans, {100, 101})
        self.assertEqual(
            [(c.vmid, c.kind, c.before, c.after) for c in cov.changes], [(100, "cadence", "daily", "hourly")]
        )
        self.assertEqual(cov.changes[0].token, "cadence:100:daily>hourly")
