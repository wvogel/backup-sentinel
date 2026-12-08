"""The banner on every page: what is going wrong right now in Backup Sentinel's own work (v4.22.1). A state is
reported by whoever detects it on every pass and shown, for every role, until it is resolved."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.services import error_state
from app.services import restore_orchestrator as orch

ROOT = Path(__file__).resolve().parents[1]
KINDS = (
    "restore_storage_disabled",
    "restore_source_error",
    "restore_queue_failed",
    "emergency_backup_not_moved",
    "emergency_backup_failed",
    "emergency_prune_failed",
    "conductor_tick_failed",
)


class ErrorStateTest(unittest.TestCase):
    def setUp(self):
        error_state.reset()
        self.addCleanup(error_state.reset)
        with orch._wait_lock:
            orch._waits.clear()
        self.addCleanup(orch._waits.clear)

    def test_a_state_stays_until_resolved_and_keeps_its_start(self):
        error_state.report(("x",), "restore_queue_failed", "/restore", why="a")
        since = error_state.active()[0]["since"]
        error_state.report(("x",), "restore_queue_failed", "/restore", why="b")
        (state,) = error_state.active()
        self.assertEqual((state["since"], state["params"], state["href"]), (since, {"why": "b"}, "/restore"))
        error_state.resolve(("x",))
        self.assertEqual(error_state.active(), [])

    def test_a_state_nobody_confirms_is_dropped(self):
        error_state.report(("x",), "conductor_tick_failed", why="a")
        later = datetime.now(UTC) + error_state.STALE + timedelta(minutes=1)
        self.assertEqual(error_state.active(later), [])

    def test_unreadable_restore_sources_are_one_line_per_storage_and_normal_waiting_is_none(self):
        orch._set_wait(1, "storage_disabled", "pbs-x")
        orch._set_wait(2, "storage_disabled", "pbs-x")
        orch._set_wait(3, "disk")
        orch._publish_waits()
        (state,) = error_state.active()
        self.assertEqual(state["kind"], "restore_storage_disabled")
        self.assertEqual(state["params"], {"value": "pbs-x", "n": 2})
        orch._clear_wait(1)
        orch._clear_wait(2)
        orch._publish_waits()
        self.assertEqual(error_state.active(), [])

    def test_every_kind_has_its_words_and_the_banner_is_on_every_page(self):
        for lang in ("de", "en"):
            words = json.loads((ROOT / "app" / "i18n" / f"{lang}.json").read_text())
            for kind in KINDS:
                self.assertIn(f"error_state.{kind}", words)
        base = (ROOT / "templates" / "base.html").read_text()
        self.assertLess(base.index('class="error-banner"'), base.index("{% block content %}"))
        self.assertIn('"error_states": _error_states()', (ROOT / "app" / "web" / "common.py").read_text())
        # every kind that is reported somewhere is a known one
        reported = set()
        for path in (
            "app/services/restore_orchestrator.py",
            "app/web/sync.py",
            "app/services/conductor/emergency_backup.py",
        ):
            text = (ROOT / path).read_text()
            reported |= {k for k in KINDS if f'"{k}"' in text}
        self.assertEqual(reported | {"restore_storage_disabled", "restore_source_error"}, set(KINDS))

    def test_the_banner_text(self):
        from app.web import common

        error_state.report(
            ("emergency_backup_not_moved", 1), "emergency_backup_not_moved", "/clusters/a",
            cluster="A", jobs="bs-emg-1", when=None, why="refused",
        )  # fmt: skip
        (line,) = common._error_states()
        self.assertEqual(line["href"], "/clusters/a")
        self.assertIn("bs-emg-1", line["text"])
        self.assertIn("refused", line["text"])

    def test_waiting_is_not_running_in_the_header_and_on_the_dashboard(self):
        common = (ROOT / "app" / "web" / "common.py").read_text()
        self.assertIn('{"running": "running", "queued": "waiting"}', common)
        dash = (ROOT / "templates" / "dashboard.html").read_text()
        self.assertIn("'waiting' if rp.state == 'queued'", dash)
        css = (ROOT / "static" / "style.css").read_text()
        self.assertEqual(css.count("transform-origin: 50% 54.1667%;"), 2)
        self.assertNotIn("queue-waiting .queue-icon", css)  # nothing spins while nothing runs
