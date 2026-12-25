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
        # Marking: what is measured now beats any estimate made earlier. Without an earlier run the end of the
        # marking (the earliest the GC can end); with one, the rest is guessed on top.
        marking = began + timedelta(seconds=506) * (100 / 43.0)
        task["progress"] = {"phase": 1, "percent": 43.0, "done": 479, "total": 1112, "phase_started": began, "at": NOW}
        (shown,) = live([bar()], task)
        assert shown["expected_end"] == marking
        (shown,) = live([bar()], task | {"last_sweep_seconds": 600})
        assert shown["expected_end"] == marking + timedelta(seconds=600)
        (shown,) = live([bar()], task | {"last_seconds": 2000})  # the last run's sweep unknown: its rest
        assert shown["expected_end"] == began + timedelta(seconds=2000)
        # a long marking: the log's end no longer shows where the phase began - it began with the task
        late = {"phase": 1, "percent": 86.0, "done": 320, "total": 372, "at": NOW}
        (long,) = live([bar()], task | {"progress": late, "started": began})
        assert long["expected_end"] == began + timedelta(seconds=506) * (100 / 86.0)
        assert "Phase 1 (mark used chunks) · 43 % · 479 of 1,112 index files" in timeline_view._real_tip(shown, TZ)
    finally:
        set_language(DEFAULT_LANGUAGE)


def test_other_bars_and_a_gc_nothing_was_seen_of_stay_as_they_are() -> None:
    ended, verify = bar(end=NOW), bar(kind="verify")
    task = {"kind": "gc", "store": "store-b", "progress": {"phase": 2, "percent": 50.0}}
    assert live([ended, verify, bar()], task) == [ended, verify, bar()]
    assert live([bar()], None) == [bar()]


def test_a_pbs_registered_for_several_clusters_is_asked_through_every_registration() -> None:
    """Seen live: the GC's bar said "takes longer than estimated" while the PBS symbol showed its log's 99 % -
    the registration asked was another cluster's, whose look does not keep this datastore."""
    began = NOW - timedelta(seconds=500)
    task = {"kind": "gc", "store": "store-a", "upid": "UPID:gc",
            "progress": {"phase": 2, "percent": 50.0, "chunks": 1, "phase_started": began, "at": NOW}}  # fmt: skip
    seen = {7: [task], 9: []}
    with (
        mock.patch.object(timeline_view.proposal_store, "pbs_hosts", return_value={7: "pbs-a", 9: "pbs-a"}),
        mock.patch.object(timeline_view.pbs_activity, "tasks", side_effect=lambda pbs_id: seen[pbs_id]),
    ):
        (shown,) = timeline_view._with_live_gc([bar(expected_end=NOW - timedelta(minutes=5))], LANES)
    assert shown["expected_end"] == began + timedelta(seconds=1000) and shown["by_log"] is True


def test_a_running_verify_ends_by_the_share_its_log_reports() -> None:
    started = datetime.now(UTC) - timedelta(hours=1)
    task = {"kind": "verify", "store": "store-a", "upid": "UPID:v", "target": "ns/x/vm/100", "started": started,
            "progress": {"percent": 50.0, "done": 5, "total": 10, "unit": "snapshots"}}  # fmt: skip
    own = bar(kind="verify", group="vm/100", upid="UPID:v", expected_end=NOW)
    foreign = bar(kind="verify", group="vm/100", ours=False)  # no UPID on its bar: by its group
    other = bar(kind="verify", group="vm/200", expected_end=NOW)
    shown = live([own, foreign, other], task)
    for found in shown[:2]:
        assert found["by_log"] is True and abs(found["expected_end"] - (started + timedelta(hours=2))) < timedelta(
            seconds=5
        )
    assert shown[2] == other  # another group's verify: what it has stays


def test_a_running_pull_tells_its_disks_from_the_last_look() -> None:
    set_language("en")
    try:
        pull = bar(kind="sync", group="vm/109", guest="app01", upid="UPID:p", expected_end=None)
        state = {
            "finished": False,
            "archive": "drive-scsi1.img.fidx",
            "since": NOW - timedelta(minutes=20),
            "done": [
                {"archive": "drive-tpmstate0-backup.img.fidx", "bytes": 8463, "rate": 12033},  # too small to tell
                {"archive": "drive-scsi0.img.fidx", "bytes": 10 * 1024**3, "rate": 2_500_000},
            ],
        }
        with mock.patch.object(timeline_view.pbs_activity, "pull", return_value=state) as seen:
            lines = timeline_view._real_tip(pull, TZ, now=NOW).split("\n")
        seen.assert_called_once_with("UPID:p")
        assert lines[-3:] == ["§ Volumes", "scsi0: ⟦100 ok⟧ 10 GiB · 20 Mb/s", "scsi1: ⟦? run⟧ since 04:04"], lines
        assert not any("tpmstate0" in line for line in lines)
        state["since"] = NOW - timedelta(days=1)  # not today's: with its date
        with mock.patch.object(timeline_view.pbs_activity, "pull", return_value=state):
            assert "scsi1: ⟦? run⟧ since 25.11. 04:24" in timeline_view._real_tip(pull, TZ, now=NOW).split("\n")
        # Nothing seen of it (no page polled, or the look is stale): the bar's text as before.
        with mock.patch.object(timeline_view.pbs_activity, "pull", return_value=None):
            assert not any("scsi" in line for line in timeline_view._real_tip(pull, TZ, now=NOW).split("\n"))
    finally:
        set_language(DEFAULT_LANGUAGE)


def test_a_finished_gc_says_what_it_freed() -> None:
    set_language("en")
    try:
        done = {**bar(), "end": NOW, "ok": True, "gc_removed": int(1.5 * 1024**3), "gc_pending": 2 * 1024**3}
        lines = timeline_view._real_tip(done, TZ, now=NOW).split("\n")
        assert "Freed: 1.5 GiB" in lines
        assert "Not removable yet (PBS's 24-hour grace): 2 GiB" in lines
        assert timeline_view.gc_freed(done)["short"] == "1.5 GiB · 2 GiB after 24 h"
        assert timeline_view.gc_freed({"gc_removed": 0, "gc_pending": 0}) == {"short": "0 B", "lines": ["Freed: 0 B"]}
        assert timeline_view.gc_freed({"gc_removed": None}) is None  # not read: nothing is claimed
    finally:
        set_language(DEFAULT_LANGUAGE)


def test_a_finished_pull_says_what_it_copied() -> None:
    set_language("en")
    try:
        done = {**bar(), "kind": "sync", "end": NOW, "ok": True, "pull_bytes": 152 * 1024**2}
        assert "Transferred: 152 MiB" in timeline_view._real_tip(done, TZ, now=NOW).split("\n")
        # with its mean rate over the whole run (a line rate: in bits)
        hour = {**done, "start": NOW - timedelta(hours=1), "pull_bytes": 45 * 1000**3}
        assert "Transferred: 42 GiB · ⌀ 100 Mb/s" in timeline_view._real_tip(hour, TZ, now=NOW).split("\n")
        # a finished backup: what it wrote, its mean rate, how long it took
        wrote = {**bar(), "kind": "backup", "start": NOW - timedelta(minutes=10), "end": NOW, "ok": True}
        tip = timeline_view._real_tip({**wrote, "written": 60 * 1024**3}, TZ, now=NOW).split("\n")
        assert tip[0] == "Backup ‖  ‖ 10 min", tip  # the headline: what, and how long it took
        assert "Written: 60 GiB · ⌀ 102 MiB/s" in tip, tip
        assert "⌀" not in timeline_view._real_tip({**wrote, "written": 0}, TZ, now=NOW)
        # a running backup: the rates its log says right now
        live = timeline_view.backup_live_line({"read_label": "120 MiB/s", "write_label": "80 MiB/s"})
        assert live == "Rate: ↓ 120 MiB/s · ↑ 80 MiB/s", live
        assert (
            timeline_view.backup_live_line({"read_label": "90 MiB/s", "write_label": "90 MiB/s"}) == "Rate: ⇅ 90 MiB/s"
        )
        assert timeline_view.backup_live_line({}) == ""
        assert timeline_view.task_yield("sync", done)["short"] == "152 MiB"
        assert timeline_view.task_yield("sync", {"pull_bytes": 0})["short"] == "0 B"  # nothing new to pull
        assert timeline_view.task_yield("sync", {"pull_bytes": None}) is None  # its log was not read
        assert timeline_view.task_yield("verify", {"pull_bytes": 5}) is None
    finally:
        set_language(DEFAULT_LANGUAGE)
