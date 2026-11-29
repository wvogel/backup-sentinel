"""All conductor notification kinds side by side (stages 2-5 and the hourly cadence): each has its own dedup
key and its texts in both languages; stage 5's `restore_held` stays one per run for good (pure)."""

import json
import unittest
from pathlib import Path
from unittest import mock

from app.services import notifications as n

WORDS = {
    lang: json.loads((Path(__file__).resolve().parents[1] / "app" / "i18n" / f"{lang}.json").read_text("utf-8"))
    for lang in ("de", "en")
}


class NotifyKinds(unittest.TestCase):
    def send_all(self):
        keys, sent = [], []
        with (
            mock.patch.object(n, "_should_send", side_effect=lambda key, *a: keys.append(key) or True),
            mock.patch.object(n, "send_gotify", side_effect=lambda **kw: sent.append(kw)),
        ):
            for kind in n.CONDUCTOR_KINDS:
                n.notify_conductor(kind, "pbs-a/store-a", "7")
        return keys, sent

    def test_every_kind_has_its_own_dedup_key(self):
        keys, sent = self.send_all()
        self.assertEqual(len(keys), len(n.CONDUCTOR_KINDS))
        self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual(len({s["notification_type"] for s in sent}), len(n.CONDUCTOR_KINDS))

    def test_the_new_kinds_and_restore_held_coexist(self):
        new = {"hourly_missed", "emergency_backup_ran", "foreign_backup_job", "backup_target_unreachable"}
        self.assertTrue(new | {"restore_held"} <= set(n.CONDUCTOR_KINDS))
        self.assertIn("restore_held", n._CONDUCTOR_FOREVER)  # once per run (detail = run id), for good
        self.assertFalse(new & n._CONDUCTOR_FOREVER)
        keys, _sent = self.send_all()
        self.assertIn("conductor:restore_held:pbs-a/store-a:7", keys)

    def test_every_kind_has_its_texts_in_both_languages(self):
        for kind in n.CONDUCTOR_KINDS:
            prefix = f"conductor_backup.notify_{kind}" if kind in n._CONDUCTOR_BACKUP else f"notify.conductor_{kind}"
            for lang, words in WORDS.items():
                for part in ("title", "message"):
                    self.assertIn(f"{prefix}_{part}", words, (lang, kind))
