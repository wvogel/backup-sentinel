"""Notifications of Backup Sentinel's own backups (stage 3; gated: database)."""

import os
import unittest
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import test_conductor_backup_exec as base

from app import db
from app.services import notifications
from app.services.conductor import backup_exec, observer


def setUpModule() -> None:
    db.init_db()


class Notify(base.ExecCase):
    def setUp(self) -> None:
        super().setUp()
        self.sent: list[tuple] = []
        self.params: list[tuple] = []
        patch = mock.patch.object(notifications, "notify_conductor", side_effect=self.record)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_failed_backup_is_notified_once_a_lock_timeout_not(self) -> None:
        self.act(self.action(100))
        self.fake.finish(self.own()["upid"], "job errors")
        self.act(now=base.NOW + base.timedelta(minutes=1))
        self.assertEqual([(k, s) for k, s, _d in self.sent], [("backup_failed", "pve-berlin/100")])
        self.act(now=base.NOW + base.timedelta(minutes=2))
        self.assertEqual(len(self.sent), 1)

    def test_an_unknown_outcome_closed_is_notified(self) -> None:
        self.fake.fail_next["POST"] = base.observer.APIError("timed out")
        self.act(self.action(100))
        for minutes in (1, 2):
            self.act(now=base.NOW + base.timedelta(minutes=minutes))
        self.assertEqual([(k, d) for k, _s, d in self.sent], [("backup_unknown", "2026-11-29")])  # per guest and day

    def test_failed_twice_is_notified_from_the_state(self) -> None:
        from dataclasses import replace

        obs = self.obs()
        guests = tuple(replace(g, needs_attention=g.vmid == 101) for g in obs.state.guests)
        obs = replace(obs, state=replace(obs.state, guests=guests))
        backup_exec.notify_state(obs, base.NOW)
        self.assertEqual(self.sent, [("backup_failed_twice", "pve-berlin/101", "2026-11-29")])

    # --- L2 ---

    def test_an_emergency_job_run_is_notified_once_per_run(self) -> None:
        from app.services.conductor import emergency_backup, observer

        start = base.NOW - base.timedelta(hours=1)
        run = {"id": "", "user": "root@pam", "starttime": int(start.timestamp()),
               "endtime": int((start + base.timedelta(minutes=20)).timestamp()), "status": "OK"}  # fmt: skip
        foreign = {**run, "id": "100", "user": "someone@pve"}  # a single guest's run by a person: not ours
        with mock.patch.object(observer, "_recent_runs", return_value=[run, foreign]), \
                mock.patch.object(emergency_backup, "is_emergency_run", return_value=True):  # fmt: skip
            backup_exec.notify_state(self.obs(), base.NOW)
        ran = [(s, d) for k, s, d in self.sent if k == "emergency_backup_ran"]
        self.assertEqual(ran, [("pve-berlin/pve-node-1", "2026-11-29 20:00 – 20:20"),
                               ("pve-berlin/pve-node-2", "2026-11-29 20:00 – 20:20")])  # fmt: skip
        self.assertIn("emergency_backup_ran", notifications._CONDUCTOR_PER_DETAIL)  # the run (detail) dedups

    def test_an_enabled_foreign_job_on_an_active_cluster_is_notified_daily(self) -> None:
        db.replace_scheduled_jobs(("cluster", self.cid), [
            {"kind": "backup", "job_id": "backup-a", "storage": "pbs-a", "schedule": "21:00", "vmids": [100],
             "enabled": True},
            {"kind": "backup", "job_id": "backup-off", "storage": "pbs-a", "schedule": "21:00", "vmids": [100],
             "enabled": False},
        ])  # fmt: skip
        db.set_conductor_cluster(self.cid, active_since=base.NOW - base.timedelta(hours=2))
        backup_exec.notify_state(self.obs(), base.NOW)  # the stored inventory is from before the takeover
        self.assertEqual([k for k, _s, _d in self.sent if k == "foreign_backup_job"], [])
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE clusters SET last_pve_sync_success_at = %s WHERE id = %s",
                        (base.NOW - base.timedelta(minutes=30), self.cid))  # fmt: skip
            conn.commit()
        backup_exec.notify_state(self.obs(), base.NOW)
        self.assertEqual([(s, d) for k, s, d in self.sent if k == "foreign_backup_job"],
                         [("pve-berlin/backup-a", "2026-11-29")])  # fmt: skip
        self.sent.clear()
        backup_exec.notify_state(self.obs(mode="dry_run"), base.NOW)
        self.assertEqual([k for k, _s, _d in self.sent if k == "foreign_backup_job"], [])

    def record(self, kind: str, subject: str, detail: str = "", **params) -> None:
        self.sent.append((kind, subject, detail))
        self.params.append((kind, params))

    def unreachable(self) -> list[tuple]:
        return [(s, d) for k, s, d in self.sent if k == "backup_target_unreachable"]

    def night(self, known: bool, hours: int = 8):
        """The observation in the cluster's night with the target datastore observed or not."""
        from dataclasses import replace

        obs = self.obs()
        cluster = replace(obs.state.clusters[0], night_end=base.NOW + base.timedelta(hours=hours))
        store = replace(obs.state.datastores[0], known=known)
        return replace(obs, state=replace(obs.state, clusters=(cluster,), datastores=(store,)))

    def test_a_single_tick_without_the_target_is_no_alarm(self) -> None:
        minute = base.timedelta(minutes=1)
        backup_exec.notify_state(self.night(False), base.NOW)
        backup_exec.notify_state(self.night(False), base.NOW + 5 * minute)  # the 5 minutes it is not asked again
        backup_exec.notify_state(self.night(True), base.NOW + 6 * minute)  # it answers again: forgotten
        backup_exec.notify_state(self.night(False), base.NOW + 16 * minute)  # a new gap starts counting here
        backup_exec.notify_state(self.night(False), base.NOW + 30 * minute)
        self.assertEqual(self.unreachable(), [])

    def test_a_target_unobserved_for_15_minutes_is_notified_with_reason_and_since(self) -> None:
        minute = base.timedelta(minutes=1)
        why = {("pbs", base.PBS): "pbs-a: PBS API request timed out"}
        with mock.patch.object(observer, "unreadable", return_value=why):
            for after in (0, 5, 14):
                backup_exec.notify_state(self.night(False), base.NOW + after * minute)
            self.assertEqual(self.unreachable(), [])
            backup_exec.notify_state(self.night(False), base.NOW + 15 * minute)
        self.assertEqual(self.unreachable(), [(f"pve-berlin/{base.PBS}/{base.STORE}", "")])  # no bare date line
        (params,) = [p for k, p in self.params if k == "backup_target_unreachable"]
        self.assertEqual((params["minutes"], params["reason"]), (15, "pbs-a: PBS API request timed out"))
        self.assertRegex(params["since"], r"^\d\d\.\d\d\.\d{4} \d\d:\d\d$")
        self.assertNotIn("backup_target_unreachable", notifications._CONDUCTOR_PER_DETAIL)  # once in 24 h per target

    def test_the_datastores_own_reason_comes_first_and_the_day_is_no_night(self) -> None:
        minute = base.timedelta(minutes=1)
        why = {("datastore", base.PBS, base.STORE): "maintenance mode offline", ("pbs", base.PBS): "other"}
        with mock.patch.object(observer, "unreadable", return_value=why):
            backup_exec.notify_state(self.night(False), base.NOW)
            backup_exec.notify_state(self.night(False, hours=-1), base.NOW + 20 * minute)  # the night is over
            self.assertEqual(self.unreachable(), [])
            backup_exec.notify_state(self.night(False), base.NOW + 21 * minute)
        (params,) = [p for k, p in self.params if k == "backup_target_unreachable"]
        self.assertEqual((params["minutes"], params["reason"]), (21, "maintenance mode offline"))

    def test_the_new_kinds_have_texts_in_both_languages(self) -> None:
        from app.i18n import t

        for kind in ("emergency_backup_ran", "foreign_backup_job", "backup_target_unreachable", "hourly_missed"):
            for part in ("title", "message"):
                key = f"conductor_backup.notify_{kind}_{part}"
                self.assertNotEqual(t(key), key)


class Texts(unittest.TestCase):
    def test_the_real_texts_and_dedup(self) -> None:
        import uuid

        subject = f"pve-berlin/{uuid.uuid4().hex[:8]}"  # the dedup lives in the database across runs
        sent = []
        with mock.patch.object(notifications, "send_gotify", side_effect=lambda **kw: sent.append(kw)):
            notifications.notify_conductor("backup_failed", subject, "77", exitstatus="job errors")
            notifications.notify_conductor("backup_failed", subject, "77")
            notifications.notify_conductor("backup_failed", subject, "78")  # another attempt
        self.assertEqual(len(sent), 2)
        self.assertIn(subject, sent[0]["title"])
        self.assertEqual(sent[0]["notification_type"], "conductor_backup_failed")
