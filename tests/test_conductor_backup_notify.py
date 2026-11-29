"""Notifications of Sentinel's own backups (stage 3; gated: database)."""

import os
import unittest
from unittest import mock

if os.environ.get("BSENTINEL_DB_TESTS") != "1":
    raise unittest.SkipTest("set BSENTINEL_DB_TESTS=1 to run database tests (they truncate all tables)")

import test_conductor_backup_exec as base

from app import db
from app.services import notifications
from app.services.conductor import backup_exec


def setUpModule() -> None:
    db.init_db()


class Notify(base.ExecCase):
    def setUp(self) -> None:
        super().setUp()
        self.sent: list[tuple] = []
        patch = mock.patch.object(
            notifications, "notify_conductor", side_effect=lambda k, s, d="", **p: self.sent.append((k, s, d))
        )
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
