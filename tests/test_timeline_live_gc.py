"""A running garbage collection's bar in the timeline: what its log says right now, from the last look of an
open page (no PBS is asked)."""

from datetime import UTC, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from app.i18n import DEFAULT_LANGUAGE, set_language
from app.services.conductor import timeline_view

NOW = datetime(2026, 11, 26, 3, 24, tzinfo=UTC)
TZ = ZoneInfo("Europe/Berlin")
LANES = {"ds:pbs-a/store-a": {"kind": "datastore", "host": "pbs-a", "store": "store-a"}}


def bar(**extra):
    return {
        "lane": "ds:pbs-a/store-a", "kind": "gc", "group": "", "guest": None, "ok": None, "ours": True,
        "start": NOW - timedelta(hours=5), "end": None, "expected_end": NOW + timedelta(hours=3), "detail": "",
    } | extra  # fmt: skip


def live(real, task):
    with (
        mock.patch.object(timeline_view.proposal_store, "pbs_hosts", return_value={7: "pbs-a"}),
        mock.patch.object(timeline_view.pbs_activity, "tasks", return_value=[task] if task else []),
    ):
        return timeline_view._with_live_gc(real, LANES)


def test_a_running_gc_shows_its_phase_and_ends_by_its_log() -> None:
    set_language("en")
    try:
        began = NOW - timedelta(seconds=506)
        task = {
            "kind": "gc", "store": "store-a",
            "progress": {"phase": 2, "percent": 23.0, "chunks": 585534, "phase_started": began, "at": NOW},
        }  # fmt: skip
        (shown,) = live([bar()], task)
        assert shown["expected_end"] == began + timedelta(seconds=506) * (100 / 23.0)
        lines = timeline_view._real_tip(shown, TZ, now=NOW).split("\n")
        assert "Phase 2 (remove unused chunks) · 23 %" in lines
        assert any("expected to finish around" in line and "04:52" in line for line in lines)
        # Marking without an earlier run: the phase and share, the end stays the estimate from earlier runs.
        task["progress"] = {"phase": 1, "percent": 43.0, "done": 479, "total": 1112, "phase_started": began, "at": NOW}
        (shown,) = live([bar()], task)
        assert shown["expected_end"] == NOW + timedelta(hours=3)
        assert "Phase 1 (mark used chunks) · 43 % · 479 of 1,112 index files" in timeline_view._real_tip(shown, TZ)
    finally:
        set_language(DEFAULT_LANGUAGE)


def test_other_bars_and_a_gc_nothing_was_seen_of_stay_as_they_are() -> None:
    ended, verify = bar(end=NOW), bar(kind="verify")
    task = {"kind": "gc", "store": "store-b", "progress": {"phase": 2, "percent": 50.0}}
    assert live([ended, verify, bar()], task) == [ended, verify, bar()]
    assert live([bar()], None) == [bar()]
