"""The month's usage of a datastore (PBS's own series) and what a backup wrote: read, thinned, laid out."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.services import pbs, topology_store
from app.services.conductor import dryrun, timeline_view

ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 11, 21, tzinfo=UTC)


class UsageHistoryTests(unittest.TestCase):
    def test_series_is_read_in_permille(self) -> None:
        row = {"history": [0.5, None, 0.7712, 1.4], "history-start": int(START.timestamp()), "history-delta": 1800}
        got = pbs.usage_history(row)
        self.assertEqual(got["history"], [500, None, 771, 1000])
        self.assertEqual(got["history_start"], START)
        self.assertEqual(got["history_delta"], 1800)

    def test_long_series_is_thinned_and_its_step_grows(self) -> None:
        row = {"history": [0.1] * 1440, "history-start": int(START.timestamp()), "history-delta": 1800}
        got = pbs.usage_history(row)
        self.assertLessEqual(len(got["history"]), pbs.HISTORY_POINTS)
        self.assertEqual(got["history_delta"], 1800 * 24)

    def test_no_series_is_none(self) -> None:
        for row in ({}, {"history": [0.5], "history-start": 1, "history-delta": 60}, {"history": "x"},
                    {"history": [None, None, 0.2], "history-start": 5, "history-delta": 60},
                    {"history": [0.1, 0.2], "history-start": 5, "history-delta": 0}):  # fmt: skip
            self.assertIsNone(pbs.usage_history(row)["history"], row)


STORE = {"history": [400, None, 450, 500], "history_start": START, "history_delta": 10 * 86400, "total_bytes": 1000}


class UsageChartTests(unittest.TestCase):
    def test_change_and_span(self) -> None:
        chart = topology_store.usage_chart(STORE, None)
        self.assertEqual(chart["points"], "400,,450,500")
        self.assertEqual((chart["span_days"], chart["days"], chart["delta_bytes"]), (30, 30, 100))
        self.assertIsNone(chart["ahead_days"])

    def test_forecast_is_drawn_only_while_near(self) -> None:
        self.assertEqual(topology_store.usage_chart(STORE, 8)["ahead_days"], 8)
        self.assertEqual(topology_store.usage_chart(STORE, 400)["ahead_days"], 400)  # the chart cuts it off

    def test_without_series_no_chart(self) -> None:
        self.assertIsNone(topology_store.usage_chart({"total_bytes": 5}, 3))
        self.assertIsNone(topology_store.usage_chart({**STORE, "history": [None, 5]}, 3))

    def test_own_trend_reads_the_last_two_weeks_only(self) -> None:
        now = START + timedelta(days=30)
        # flat for 16 days, then +10 permille a day: the month's line is slower than the last two weeks'
        points = [500] * 17 + [500 + 10 * i for i in range(1, 15)]
        trend = topology_store.usage_trend(points, START, 86400, now)
        self.assertEqual((trend["known"], trend["days"]), (True, 14))
        self.assertEqual(trend["full_at"], START + timedelta(days=30 + 36))  # 360 permille left at 10 a day
        chart = topology_store.usage_chart(
            {"history": points, "history_start": START, "history_delta": 86400, "total_bytes": 1000}, 50, now
        )
        self.assertEqual((chart["ahead_days"], chart["trend_ahead_days"]), (50, 36))
        self.assertEqual(trend["slope"], 10)  # permille a day: the chart draws the line on by it

    def test_a_far_forecast_still_reaches_the_chart(self) -> None:
        # Neither forecast is left out for being far off: the chart cuts the line at its right edge.
        now = START + timedelta(days=30)
        points = [500 + i for i in range(31)]
        chart = topology_store.usage_chart(
            {"history": points, "history_start": START, "history_delta": 86400, "total_bytes": 1000}, 900, now
        )
        self.assertEqual(chart["ahead_days"], 900)
        self.assertGreater(chart["trend_ahead_days"], 60)
        script = (ROOT / "static/js/common.js").read_text(encoding="utf-8")
        self.assertIn("slopeText", script)
        self.assertIn("Math.floor(share * 100)", script)

    def test_own_trend_says_when_nothing_fills(self) -> None:
        now = START + timedelta(days=30)
        falling = topology_store.usage_trend([700 - i for i in range(31)], START, 86400, now)
        self.assertEqual(falling["slope"], -1)
        self.assertEqual((falling["known"], falling["full_at"]), (True, None))
        self.assertFalse(topology_store.usage_trend([500, None, None, 510], START, 86400, now)["known"])
        self.assertFalse(topology_store.usage_trend([500, 501, 502, 503, 504], START, 86400, now)["known"])  # 4 days

    def test_tooltip_has_the_chart_and_no_meter(self) -> None:
        template = (ROOT / "templates" / "_topology.html").read_text(encoding="utf-8")
        self.assertIn("⟦chart|", template)
        script = (ROOT / "static" / "js" / "common.js").read_text(encoding="utf-8")
        self.assertIn("const CHART = ", script)
        self.assertIn("topology.full_trend", template)
        self.assertIn('"tip-chart-ahead is-own"', script)
        # the axis runs from nothing to the whole
        self.assertIn("y1: y(0), y2: y(0) })", script)
        for lang in ("de", "en"):
            words = (ROOT / "app" / "i18n" / f"{lang}.json").read_text(encoding="utf-8")
            line = next(ln for ln in words.splitlines() if '"cluster.datastore_tooltip"' in ln)
            self.assertNotIn("⟦", line)


class BackupWrittenTests(unittest.TestCase):
    def bar(self, **more) -> dict:
        at = datetime(2026, 12, 21, 17, 33, tzinfo=UTC)
        return {"kind": "backup", "group": "vm/103", "guest": "app01", "start": at, "end": at + timedelta(minutes=24),
                "ok": True, "node": "pve2", **more}  # fmt: skip

    def test_nearest_run_of_the_guest_gives_the_size(self) -> None:
        bar, other, running = self.bar(), self.bar(group="vm/104"), self.bar(end=None)
        runs = [
            {"guest_type": "qemu", "vmid": 103, "started_at": bar["start"] + timedelta(minutes=2), "transferred_bytes": 5 * 1024**3},
            {"guest_type": "qemu", "vmid": 103, "started_at": bar["start"] - timedelta(days=1), "transferred_bytes": 1},
            {"guest_type": "qemu", "vmid": 104, "started_at": bar["start"] + timedelta(hours=1), "transferred_bytes": 7},
        ]  # fmt: skip
        dryrun._backups_written([bar, other, running], runs)
        self.assertEqual(bar["written"], 5 * 1024**3)
        self.assertNotIn("written", other)
        self.assertNotIn("written", running)

    def test_what_the_own_task_read_itself_stays(self) -> None:
        bar = self.bar(written=3 * 1024**3)  # read from the log when the backup was settled
        runs = [{"guest_type": "qemu", "vmid": 103, "started_at": bar["start"], "transferred_bytes": 9}]
        dryrun._backups_written([bar], runs)
        self.assertEqual(bar["written"], 3 * 1024**3)

    def test_a_run_without_a_size_never_lends_its_neighbours(self) -> None:
        bar = self.bar()
        runs = [
            {"guest_type": "qemu", "vmid": 103, "started_at": bar["start"], "transferred_bytes": None},
            {"guest_type": "qemu", "vmid": 103, "started_at": bar["start"] + timedelta(minutes=8), "transferred_bytes": 9},
        ]  # fmt: skip
        dryrun._backups_written([bar], runs)
        self.assertNotIn("written", bar)

    def test_tooltip_says_what_was_written(self) -> None:
        tip = timeline_view._real_tip(self.bar(written=5 * 1024**3), ZoneInfo("Europe/Berlin"))
        self.assertIn("5 GiB", tip)
        self.assertNotIn("GiB", timeline_view._real_tip(self.bar(), ZoneInfo("Europe/Berlin")))


if __name__ == "__main__":
    unittest.main()
