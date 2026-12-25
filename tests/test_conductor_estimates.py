"""Estimates by size: a verify from what it reads and the datastore's pace, a first pull from the newest
snapshot's size and its share of the line. Pure."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from conductor_factories import DS_A, DS_B, NOW, guest, snap, state

from app.services.conductor import dryrun, estimates, offsite_observe
from app.services.conductor.model import Action, Task
from app.web import activity

GB = 1024**3
GROUP_A = (*DS_A, "", "vm/100")
GROUP_B = (*DS_B, "", "vm/100")
TOKENS = frozenset({"backup-sentinel@pbs!main-collector"})


def sized(ended, size, **kw):
    return replace(snap(ended, **kw), size=size)


def verify(seconds, *, est_bytes=None, snapshot_time=None, ds=DS_A, ended=NOW - timedelta(days=1), ok=True):
    return {"kind": "verify", "pbs_host": ds[0], "store": ds[1], "ns": "", "grp": "vm/100", "ok": ok,
            "started_at": ended - timedelta(seconds=seconds), "ended_at": ended, "est_bytes": est_bytes,
            "snapshot_time": snapshot_time}  # fmt: skip


def pull(seconds, est_bytes, est_bps, ended=NOW - timedelta(days=1)):
    return {"id": 9, "kind": "sync", "pbs_host": DS_B[0], "store": DS_B[1], "ns": "", "grp": "vm/999", "ok": True,
            "upid": "UPID:old", "started_at": ended - timedelta(seconds=seconds), "ended_at": ended, "detail": "",
            "est_bytes": est_bytes, "est_bps": est_bps, "route_id": 1, "job_id": "j"}  # fmt: skip


def test_one_task_reads_the_largest_snapshot_in_full_and_a_twentieth_of_each_further_one() -> None:
    assert estimates.data_bytes([100 * GB]) == 100 * GB
    assert estimates.data_bytes([100 * GB, 80 * GB, None, 60 * GB]) == int(100 * GB + 0.05 * 140 * GB)
    assert estimates.data_bytes([None, 0]) is None


def test_a_verify_reads_the_open_snapshots_only() -> None:
    snaps = [sized(NOW - timedelta(days=2), 100 * GB, verified=NOW - timedelta(days=1)),
             sized(NOW - timedelta(days=1), 40 * GB), sized(NOW, 20 * GB)]  # fmt: skip
    assert estimates.open_bytes(snaps) == 20 * GB  # the newest open one: PBS takes it first and reads it whole
    assert estimates.open_bytes(snaps[:1]) is None  # nothing open


def test_each_further_open_snapshot_costs_a_measured_time_not_a_share_of_its_size() -> None:
    snaps = [sized(NOW - timedelta(days=i), (i + 1) * 500 * GB) for i in range(5)]
    rate = 1 / (100 * 1024 * 1024)  # 100 MiB/s
    size = estimates.open_bytes(snaps, rate)
    # the newest (500 GB) in full, the four older ones at LATER_SNAPSHOT_S each - whatever their size
    assert size == 500 * GB + int(4 * estimates.LATER_SNAPSHOT_S / rate)
    assert estimates.verify_seconds(size, rate) == int(500 * GB * rate + 4 * estimates.LATER_SNAPSHOT_S)
    assert estimates.open_bytes(snaps[:1], rate) == 500 * GB  # one open snapshot: nothing added


def test_the_pace_of_a_datastore_is_the_median_of_its_latest_verifies() -> None:
    at = NOW - timedelta(days=3)
    snaps = {GROUP_A: (sized(at + timedelta(minutes=10), 50 * GB, time=at),)}
    rows = [
        verify(1000, est_bytes=100 * GB),  # 10 s per GB
        verify(3000, est_bytes=100 * GB),  # 30
        verify(1000, snapshot_time=at),  # before the size was stored: the snapshot's size as listed, 20
        verify(30, est_bytes=100 * GB),  # too short to say anything
        verify(9000, est_bytes=100 * GB, ok=False),
        verify(500, est_bytes=None),  # nothing known about what it read
    ]
    rates = estimates.verify_rates(rows, snaps)
    assert round(rates[DS_A] * GB) == 20
    assert estimates.verify_rate(rates, DS_B) == rates[DS_A]  # no verify there yet: the others' median
    assert estimates.verify_rate({}, DS_A) is None
    assert estimates.verify_seconds(200 * GB, rates[DS_A]) == 4000
    assert estimates.verify_seconds(None, rates[DS_A]) is None


def test_a_verify_action_is_guessed_by_the_snapshots_it_names_else_by_the_groups_open_ones() -> None:
    at = NOW - timedelta(hours=5)
    s = state([], snaps={GROUP_A: (sized(at + timedelta(minutes=10), 30 * GB, time=at),)},
              verify_rate={DS_A: 10 / GB}, verify_est_bytes={GROUP_A: 80 * GB})  # fmt: skip
    group = Action(kind="start_verify", ds=DS_A, ns="", group="vm/100")
    assert dryrun.verify_estimate(group, s) == (800, 80 * GB)
    assert dryrun.verify_estimate(replace(group, snapshots=(at,)), s) == (300, 30 * GB)
    assert dryrun.verify_estimate(group, replace(s, verify_rate={})) == (None, 80 * GB)  # stored to learn from


def test_the_pulls_at_a_pbs_share_its_line_and_the_smaller_end_counts() -> None:
    running = [Task("sync", DS_B, "", "vm/1", "", DS_A, NOW, True), Task("sync", DS_B, "", "vm/2", "", ("pbs-c", "s"), NOW, True)]  # fmt: skip
    lines = {"pbs-a": 600, "pbs-b": 600}
    assert estimates.line_share([], lines, "pbs-b", "pbs-a", 600) == 600_000_000
    assert estimates.line_share(running, lines, "pbs-b", "pbs-a", 600) == 200_000_000  # third pull into pbs-b
    # pbs-a's upload carries one pull already: half of its 100 is less than a third of pbs-b's 600
    assert estimates.line_share(running, lines | {"pbs-a": 100}, "pbs-b", "pbs-a", 600) == 50_000_000
    assert estimates.line_share([], {}, "pbs-b", "pbs-a", 600, into=1) == 300_000_000  # one started beside it
    assert estimates.line_share([], {}, "pbs-b", "pbs-a", 600, out_of=2) == 200_000_000


def test_a_pull_the_other_way_takes_nothing_from_the_line() -> None:
    """Operator 2026-12-08: the line is symmetric. Pulls into a PBS share its download, pulls out of it its
    upload; a pull out of the target (or into the source) is the other direction."""
    lines = {"pbs-a": 600, "pbs-b": 600}
    out_of_target = Task("sync", ("pbs-c", "s"), "", "vm/1", "", DS_B, NOW, True)
    into_source = Task("sync", DS_A, "", "vm/2", "", ("pbs-c", "s"), NOW, True)
    assert estimates.line_share([out_of_target, into_source], lines, "pbs-b", "pbs-a", 600) == 600_000_000
    into_target = Task("sync", DS_B, "", "vm/3", "", ("pbs-c", "s"), NOW, True)
    out_of_source = Task("sync", ("pbs-c", "s"), "", "vm/4", "", DS_A, NOW, True)
    assert estimates.line_share([into_target], lines, "pbs-b", "pbs-a", 600) == 300_000_000
    assert estimates.line_share([out_of_source], lines, "pbs-b", "pbs-a", 600) == 300_000_000


def test_a_first_pull_is_the_newest_snapshot_over_its_share_of_the_line() -> None:
    g = guest(100, offsite=DS_B, route_id=1)
    snaps = {GROUP_A: (sized(NOW - timedelta(days=1), 500 * GB), sized(NOW - timedelta(hours=1), 75 * GB))}
    s = state([g], snaps=snaps, line_mbit={"pbs-a": 600, "pbs-b": 600})
    found = offsite_observe.apply(s, [], [], TOKENS, NOW)
    assert found.sync_est_basis[GROUP_B] == (75 * GB, 600_000_000)
    assert found.sync_est_s[GROUP_B] == int(75 * GB * 8 / 600_000_000)  # about 18 minutes
    # earlier first pulls into the datastore needed a third of that: zeros, compression, chunks already there
    learned = offsite_observe.apply(s, [pull(400, 90 * GB, 600_000_000)], [], TOKENS, NOW)
    assert learned.sync_est_s[GROUP_B] == int(75 * GB * 8 / 600_000_000 * (400 * 600_000_000 / (90 * GB * 8)))
    # a pull runs at the target already: half the line
    busy = replace(s, tasks=(Task("sync", DS_B, "", "vm/7", "", ("pbs-c", "s"), NOW, True),))
    assert offsite_observe.apply(busy, [], [], TOKENS, NOW).sync_est_basis[GROUP_B][1] == 300_000_000


def test_a_group_pulled_before_keeps_the_duration_of_its_last_pull() -> None:
    g = guest(100, offsite=DS_B, route_id=1)
    s = state([g], snaps={GROUP_A: (sized(NOW, 75 * GB),)})
    before = pull(1234, None, None) | {"grp": "vm/100"}
    found = offsite_observe.apply(s, [before], [], TOKENS, NOW)
    assert found.sync_est_s[GROUP_B] == 1234 and GROUP_B not in found.sync_est_basis


def test_a_running_verify_without_a_pace_in_its_log_shows_the_guess_by_size(monkeypatch) -> None:
    from app.i18n import set_language
    from app.services.conductor import engine, proposal_store

    set_language("en")
    at = NOW - timedelta(days=1)
    s = state([], snaps={GROUP_A: (sized(at + timedelta(minutes=10), 360 * GB, time=at),)},
              verify_rate={DS_A: 10 / GB}, verify_est_bytes={GROUP_A: 720 * GB})  # fmt: skip
    monkeypatch.setattr(engine, "last_state", lambda: s)
    monkeypatch.setattr(proposal_store, "pbs_hosts", lambda: {5: DS_A[0]})
    task = {"kind": "verify", "store": DS_A[1], "worker_type": "verify", "target": "vm/100",
            "started": NOW - timedelta(minutes=30), "progress": {}}  # fmt: skip
    lines = activity.task_lines(task, NOW, False, guess=activity._guesser(5))
    assert lines[1:] == ["Done: ≈ 22:30 (estimated)"]  # 720 GB at 10 s per GB = 2 h after its start (20:30 local)
    one = task | {"target": f"vm/100/{int(at.timestamp()):08X}"}
    assert activity.task_lines(one, NOW, False, guess=activity._guesser(5))[1:] == ["Done: ≈ 21:30 (estimated)"]
    late = task | {"started": NOW - timedelta(hours=3)}
    assert "later than estimated" in activity.task_lines(late, NOW, False, guess=activity._guesser(5))[1]
    assert activity.task_lines(task, NOW, False)[1:] == []  # nothing to guess from


def test_every_running_verify_and_first_pull_is_guessed_again_by_size(monkeypatch) -> None:
    """Seen live: tasks started before the rule kept their flat hour ("takes longer than estimated")."""
    from app.services.conductor import engine

    start = NOW - timedelta(minutes=30)
    pulls = (Task("sync", DS_B, "", "vm/100", "", DS_A, start, True), Task("sync", DS_B, "", "vm/7", "", DS_A, start, True))  # fmt: skip
    s = state([], tasks=pulls, verify_rate={DS_A: 10 / GB}, verify_est_bytes={GROUP_A: 720 * GB},
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (90 * GB, 200_000_000)},
              pull_factor={DS_B: 0.5})  # fmt: skip
    monkeypatch.setattr(engine, "last_state", lambda: s)
    verify = {"kind": "verify", "end": None, "group": "vm/100", "host": DS_A[0], "store": DS_A[1], "ns": "",
              "start": start, "expected_end": start + timedelta(hours=1)}  # fmt: skip
    pull_ = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
             "start": start, "src_host": DS_A[0], "expected_end": start + timedelta(hours=1)}  # fmt: skip
    again = pull_ | {"group": "vm/5"}  # pulled before: its last duration stays
    unknown = verify | {"group": "vm/8"}  # no size: what it has stays
    done = verify | {"end": NOW}
    real = [verify, pull_, again, unknown, done]
    dryrun._guess_running(real)
    assert verify["expected_end"] == start + timedelta(seconds=7200)
    # 90 GB at the line's 600 Mbit/s, half of that by experience (over that already: the pull beside it adds
    # nothing to a rest of none)
    assert pull_["expected_end"] == start + timedelta(seconds=int(90 * GB * 8 / 600_000_000 * 0.5))
    assert [b["expected_end"] for b in (again, unknown, done)] == [start + timedelta(hours=1)] * 3


def test_a_pulls_remaining_time_is_counted_only_while_its_window_is_open(monkeypatch) -> None:
    """Seen live: "≈ until Tuesday 00:08" counted straight through Monday, when no pull runs (window closed
    07:00 to 18:30)."""
    from zoneinfo import ZoneInfo

    from app.services.conductor import engine
    from app.services.conductor import settings as chain
    from app.services.conductor.model import Route

    tz = ZoneInfo("Europe/Berlin")
    windows = [{"from": [4, "17:15"], "to": [0, "07:00"]}, {"from": [0, "18:30"], "to": [1, "07:00"]}]
    spans = chain.open_spans(windows, NOW, tz)  # NOW: Saturday 21:00 local, inside the weekend window
    monday_7 = NOW + timedelta(hours=34)
    assert spans[0] == (NOW, monday_7)
    assert spans[1] == (monday_7 + timedelta(hours=11, minutes=30), monday_7 + timedelta(hours=24))
    assert chain.open_spans([], NOW, tz) == ()
    assert estimates.end_in_spans(NOW, 3600, spans) == NOW + timedelta(hours=1)
    # 40 h of work: 34 h until Monday 07:00, the other 6 h from Monday 18:30
    assert estimates.end_in_spans(NOW, 40 * 3600, spans) == monday_7 + timedelta(hours=17, minutes=30)
    assert estimates.end_in_spans(NOW, 40 * 3600, ()) == NOW + timedelta(hours=40)  # no windows known
    assert estimates.end_in_spans(NOW, 9999 * 3600, spans) is None

    start = NOW - timedelta(hours=2)
    route = Route(id=5, src=(*DS_A, ""), dst=(*DS_B, ""), window_open=True, window_end=monday_7,
                  cycle_start=NOW - timedelta(days=1), open_spans=spans)  # fmt: skip
    s = state([], routes=[route], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),),
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (int(42 * 3600 * 75e6), 1)})  # fmt: skip
    monkeypatch.setattr(engine, "last_state", lambda: s)
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "route_id": 5}  # fmt: skip
    # 42 h at 600 Mbit/s, 2 h done: 40 h left - not Monday 13:00 but Monday 24:00
    assert dryrun.running_end(bar, s) == monday_7 + timedelta(hours=17, minutes=30)
    # resumed after an abort at the window end: what the aborted runs did is done (6 h of them: 34 h left)
    resumed = replace(s, pull_run_s={GROUP_B: 6 * 3600})
    assert dryrun.running_end(bar, resumed) == monday_7
    # over its estimate: an end in the past, said as "takes longer than estimated"
    assert dryrun.running_end(bar | {"start": NOW - timedelta(hours=50)}, s) < NOW


def test_the_time_pulls_aborted_at_the_window_end_ran_counts_until_one_completes() -> None:
    def row(i, hours, **kw):
        at = NOW - timedelta(days=10 - i)
        return {"id": i, "kind": "sync", "pbs_host": DS_B[0], "store": DS_B[1], "ns": "", "grp": "vm/100",
                "started_at": at, "ended_at": at + timedelta(hours=hours), "ok": False,
                "detail": offsite_observe.WINDOW_END_DETAIL} | kw  # fmt: skip

    done = row(1, 5, ok=True, detail="")
    rows = [row(0, 9), done, row(2, 3), row(3, 4), row(4, 0) | {"ended_at": None, "ok": None, "detail": ""}]
    assert offsite_observe.run_before(rows) == {GROUP_B: 7 * 3600}  # since the completed one; the running one keeps it
    assert offsite_observe.run_before([*rows, row(5, 1, detail="failed")]) == {}


def test_a_running_pull_counts_the_disks_it_is_through_with(monkeypatch) -> None:
    from app.services import pbs_activity

    start = NOW - timedelta(hours=4)
    disks = {"drive-scsi0.img.fidx": 100 * GB, "drive-scsi1.img.fidx": 300 * GB}
    total_s = int(400 * GB * 8 / 600_000_000)
    s = state([], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),),
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (400 * GB, 1)})  # fmt: skip
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull", "archive_sizes": disks}  # fmt: skip
    live = {"archive": "drive-scsi1.img.fidx", "since": NOW - timedelta(hours=1),
            "done": [{"archive": "drive-scsi0.img.fidx", "bytes": 100 * GB, "rate": 100 * GB / (3 * 3600)}]}  # fmt: skip
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: live if upid == "UPID:pull" else None)
    # 100 GB took 3 h: 300 GB more take 9 h, 1 h of them is spent - its own pace, not the line's
    first = dict(bar)
    assert dryrun.running_end(first, s) == NOW + timedelta(hours=8) and first["by_log"] is True
    # resumed after an abort an hour ago: the first disk passed in ten minutes (its chunks were there), so the
    # estimate's pace counts (100 Mbit/s here) - for what is left by size, less the 50 minutes on this disk
    slow = replace(s, line_mbit={"pbs-a": 100, "pbs-b": 100}, pull_run_s={GROUP_B: 60})
    slow_s = int(400 * GB * 8 / 100_000_000)
    resumed = dict(bar) | {"start": NOW - timedelta(hours=1)}
    live["since"] = NOW - timedelta(minutes=50)
    live["done"] = [{"archive": "drive-scsi0.img.fidx", "bytes": GB, "rate": GB / 600}]
    assert dryrun.running_end(resumed, slow) == NOW + timedelta(seconds=slow_s * 0.75 - 3000)
    assert "by_log" not in resumed
    # nothing known from the log: by time alone
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: None)
    assert dryrun.running_end(dict(bar), s) == start + timedelta(seconds=total_s)


def test_a_resumed_pull_does_not_count_the_disks_that_are_at_the_target_already(monkeypatch) -> None:
    """Seen live 2026-12-07: the pull went on with the third of six disks (the others were there from the run
    the window had closed on); its log says nothing about those, so the estimate counted them all again."""
    from app.services import pbs_activity

    start = NOW - timedelta(hours=1)
    disks = {f"drive-scsi{i}.img.fidx": 100 * GB for i in range(4)}
    total_s = int(400 * GB * 8 / 600_000_000)
    s = state([], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),),
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (400 * GB, 1)})  # fmt: skip
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull", "archive_sizes": disks}  # fmt: skip
    live = {"archive": "drive-scsi1.img.fidx", "since": start, "done": []}
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: live)
    # nothing known of the target: all four disks, an hour of them spent
    assert dryrun.running_end(dict(bar), s) == start + timedelta(seconds=total_s)
    # the target lists scsi3 and scsi2: the disk pulled now (longer on it than its share) and one more are left
    there = {"drive-scsi3.img.fidx", "drive-scsi2.img.fidx"}
    assert dryrun.running_end(bar | {"archives_there": there}, s) == NOW + timedelta(seconds=total_s / 4)


def test_a_short_pull_beside_a_long_one_delays_it_by_its_own_rest_only(monkeypatch) -> None:
    """Seen live 2026-12-07: for the four minutes a small pull of another cluster ran at the same PBS, the long
    pull's whole rest was counted at half the line - its end jumped by three days, and back when the small one
    was through. (That one pulled OUT OF the long pull's target: the other direction, which costs nothing.)"""
    from app.services import pbs_activity
    from app.services.conductor import timeline_view as tv

    monkeypatch.setattr(pbs_activity, "pull", lambda upid: None)
    start = NOW - timedelta(hours=1)
    total_s = int(400 * GB * 8 / 600_000_000)
    long_ = Task("sync", DS_B, "", "vm/100", "", DS_A, start, True)
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull"}  # fmt: skip
    alone = state([], tasks=(long_,), line_mbit={"pbs-a": 600, "pbs-b": 600},
                  sync_est_basis={GROUP_B: (400 * GB, 1)})  # fmt: skip
    assert dryrun.running_end(dict(bar), alone) == start + timedelta(seconds=total_s)
    # a pull OUT OF this pull's target is the other direction: nothing (the case seen live)
    other_way = Task("sync", ("pbs-c", "off"), "", "vm/7", "", DS_B, NOW - timedelta(minutes=2), True)
    away = replace(alone, tasks=(long_, other_way), sync_est_s={("pbs-c", "off", "", "vm/7"): 600})
    assert dryrun.running_end(dict(bar), away) == start + timedelta(seconds=total_s)
    # another pull INTO this pull's target, ten minutes long, two of them over
    small = Task("sync", (DS_B[0], "other"), "", "vm/7", "", ("pbs-c", "off"), NOW - timedelta(minutes=2), True)
    beside = replace(alone, tasks=(long_, small), sync_est_s={(DS_B[0], "other", "", "vm/7"): 600})
    assert dryrun.running_end(bar, beside) == start + timedelta(seconds=total_s + 240)  # half of its 8 minutes
    assert (bar["guess_basis"]["beside"], bar["guess_basis"]["shared"]) == (1, 240)
    assert any("4 min" in line for line in tv.pull_basis_lines(bar["guess_basis"]))
    # one nothing is known of: an hour of it, but never more than this pull's own rest (here: less than that)
    unknown = replace(alone, tasks=(long_, replace(small, group="", ours=False)))
    assert dryrun.running_end(dict(bar), unknown) == start + timedelta(seconds=total_s + (total_s - 3600) / 2)


def test_a_running_pull_says_what_its_end_is_counted_from(monkeypatch) -> None:
    """Seen live 2026-12-07: one pull's end moved by days between two looks and nothing on the page said which
    figure had moved. The bar carries them, and its text names each."""
    from app.i18n import set_language
    from app.services import pbs_activity
    from app.services.conductor import timeline_view as tv

    start = NOW - timedelta(hours=1)
    disks = {f"drive-scsi{i}.img.fidx": 100 * GB for i in range(4)}
    total_s = int(400 * GB * 8 / 600_000_000)
    s = state([], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),),
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (400 * GB, 1)},
              pull_run_s={GROUP_B: 1800})  # fmt: skip
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull", "archive_sizes": disks,
           "archives_there": {"drive-scsi3.img.fidx", "drive-scsi2.img.fidx"}}  # fmt: skip
    live = {"archive": "drive-scsi1.img.fidx", "since": start, "done": []}
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: live)
    dryrun.running_end(bar, s)
    basis = bar["guess_basis"]
    assert (basis["source"], basis["size"], basis["bps"]) == ("size", 400 * GB, 600_000_000)
    assert (basis["seconds"], basis["before"], basis["elapsed"]) == (total_s, 1800, 3600)
    assert basis["left_time"] == total_s - 3600 - 1800
    assert (basis["disks"], basis["disks_open"], basis["disks_there"]) == (4, 2, 2)
    assert basis["bytes_open"] == 200 * GB and basis["measured"] is False
    assert basis["left"] == min(basis["left_time"], basis["left_disks"])
    set_language("de")
    text = tv.pull_basis_lines(basis, "26.11. 03:10")
    assert text[0].startswith("Gelaufen: ") and "in abgebrochenen Läufen" in text[0]
    assert text[1] == "Fertig: ≈ 26.11. 03:10"
    assert text[2].startswith("Gesamt: ≈ ") and "600 Mb/s" in text[2]
    assert tv.pull_basis_lines(basis, "26.11. 03:10", late=True)[1].startswith("Fertig: später als geschätzt")
    head = tv.pull_live_lines(None, UTC, NOW, basis)
    assert head == ["§ Volumes · 2 von 4 offen · 200 GiB · 2 schon am Ziel · Tempo geschätzt"], head
    assert text[3].startswith("Rest: ≈ ") and " nach Zeit · ≈ " in text[3] and text[3].endswith(" nach Volumes")
    # no look at the log: by time alone, and said so
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: None)
    dryrun.running_end(bar, s)
    assert "left_disks" not in bar["guess_basis"]
    assert "kein Log gelesen" in tv.pull_basis_lines(bar["guess_basis"])[-1]


def test_a_volume_that_outruns_the_pace_of_the_ones_before_counts_as_its_upper_bound(monkeypatch) -> None:
    """Seen live 2026-12-25: a big data disk passed quickly because little of it was new; the pace per byte of
    its size made the small disk after it a matter of minutes, and it ran on for half an hour under "about
    1 min left". Once the disk pulled has taken longer than counted, all that is known is its upper bound."""
    from app.i18n import set_language
    from app.services import pbs_activity
    from app.services.conductor import timeline_view as tv

    start = NOW - timedelta(hours=3)
    big, small = "drive-scsi1.img.fidx", "drive-scsi0.img.fidx"
    disks = {big: 6000 * GB, small: 150 * GB}
    s = state([], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),), sync_est_s={GROUP_B: 7 * 3600})
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull", "archive_sizes": disks,
           "archives_there": {big}}  # fmt: skip
    rate = 10_000_000  # bytes per second over the line
    done = [{"archive": big, "bytes": 90 * GB, "rate": rate}]  # 90 GiB of 6000 were new
    took = 90 * GB / rate
    # two minutes into the small disk: still by the pace of the one before (150/6000 of its time: four minutes)
    live = {"archive": small, "since": NOW - timedelta(minutes=2), "done": done}
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: live)
    dryrun.running_end(bar, s)
    basis = bar["guess_basis"]
    assert basis["overrun"] is False and basis["measured"] is True
    assert basis["left_disks"] == pytest.approx(took * 150 / 6000 - 120)
    assert basis["disks_there"] == 0  # the disk that is through is not "already there" a second time
    # half an hour into it: the pace is refuted - at most all of it at the line's rate, less the time spent
    live["since"] = NOW - timedelta(minutes=30)
    bar.pop("by_log", None)
    dryrun.running_end(bar, s)
    basis = bar["guess_basis"]
    assert basis["overrun"] is True and basis["measured"] is False and "by_log" not in bar
    assert basis["left_disks"] == pytest.approx(150 * GB / rate - 1800)
    assert basis["left"] == min(basis["left_time"], basis["left_disks"])  # the guess by time holds below the bound
    set_language("de")
    rest = tv.pull_basis_lines(basis)[-1]
    assert rest.startswith("Rest: ≈ ") and " · höchstens " in rest and rest.endswith(" nach Volumes"), rest
    assert tv.pull_live_lines(None, UTC, NOW, basis) == ["§ Volumes · 1 von 2 offen · 150 GiB · Tempo geschätzt"]


def test_a_pull_the_state_has_no_estimate_for_counts_its_stored_guess_in_the_open_windows(monkeypatch) -> None:
    """Seen live 2026-12-07: in the ticks whose state had nothing to estimate the pull from, the guess stored at
    its start was shown as it was - 24 h 40 min after the start, straight across the closed day."""
    from app.services import pbs_activity
    from app.services.conductor.model import Route

    monkeypatch.setattr(pbs_activity, "pull", lambda upid: None)
    start = NOW - timedelta(hours=4)
    close = NOW + timedelta(hours=8)
    reopen = close + timedelta(hours=11, minutes=30)
    route = Route(id=5, src=(*DS_A, ""), dst=(*DS_B, ""), window_open=True, window_end=close,
                  cycle_start=NOW - timedelta(days=1), open_spans=((NOW, close), (reopen, reopen + timedelta(hours=12))))  # fmt: skip
    s = state([], routes=[route], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),))
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull", "route_id": 5,
           "expected_end": start + timedelta(hours=24)}  # fmt: skip
    # 24 h of work, 4 done: 8 more fit before the window closes, the other 12 after it opens again
    assert dryrun.running_end(bar, s) == reopen + timedelta(hours=12)
    assert bar["open_spans"] == route.open_spans
    assert dryrun.running_end(bar | {"expected_end": None}, s) is None  # nothing stored either: nothing is said


def test_a_pull_whose_end_cannot_be_guessed_says_nothing_instead_of_its_stored_guess(monkeypatch) -> None:
    """The guess stored at a pull's start knows no windows: where no end can be worked out (or working it out
    fails), no end is shown - a verify keeps its stored one."""
    from app.services.conductor import engine

    start = NOW - timedelta(hours=4)
    s = state([], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),))
    engine.reset()
    try:
        engine._set_last((type("O", (), {"state": s})(), []))
        pull = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
                "start": start, "src_host": "", "expected_end": start + timedelta(hours=24)}  # fmt: skip
        verify = pull | {"kind": "verify"}
        broken = pull | {"src_host": DS_A[0]}
        monkeypatch.setattr(dryrun, "_pull_end", lambda bar, key, state: 1 / 0 if bar["src_host"] else None)
        dryrun._guess_running([pull, verify, broken])
        assert pull["expected_end"] is None and broken["expected_end"] is None
        assert verify["expected_end"] == start + timedelta(hours=24)
    finally:
        engine.reset()


def test_a_resumed_pull_takes_its_pace_from_the_disks_it_really_fetched(monkeypatch) -> None:
    """Seen live: one disk through at a known rate, four more to go, and the bar still said "takes longer than
    estimated" against a flat hour. What is left: each open disk by its size at the measured pace, the one
    pulled now less the time on it, counted in the open windows."""
    from app.services import pbs_activity
    from app.services.conductor.model import Route

    tib = 1024 * GB
    start = NOW - timedelta(hours=8)
    disks = {"drive-scsi0.img.fidx": 50 * GB, "drive-scsi1.img.fidx": tib, "drive-scsi2.img.fidx": 2 * tib,
             "drive-scsi3.img.fidx": 2 * tib}  # fmt: skip
    rate = tib / (5 * 3600)  # the fetched disk: 1 TiB in 5 h
    live = {"archive": "drive-scsi2.img.fidx", "since": NOW - timedelta(hours=3),
            "done": [{"archive": "drive-scsi0.img.fidx", "bytes": GB, "rate": GB / 30},  # was there already
                     {"archive": "drive-scsi1.img.fidx", "bytes": tib, "rate": rate}]}  # fmt: skip
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: live)
    close = NOW + timedelta(hours=10)
    spans = ((NOW, close), (close + timedelta(hours=11, minutes=30), close + timedelta(hours=24)))
    route = Route(id=5, src=(*DS_A, ""), dst=(*DS_B, ""), window_open=True, window_end=close,
                  cycle_start=NOW - timedelta(days=1), open_spans=spans)  # fmt: skip
    # the stored estimate is long over (an hour, aborted runs before it): the log's pace wins all the same
    s = state([], routes=[route], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),),
              sync_est_s={GROUP_B: 3600}, pull_run_s={GROUP_B: 7200})  # fmt: skip
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull", "archive_sizes": disks, "route_id": 5}  # fmt: skip
    # 2 TiB at 5 h per TiB less 3 h on it = 7 h, then 10 h more: 17 h, 10 of them fit before the window closes
    assert dryrun.running_end(bar, s) == close + timedelta(hours=11, minutes=30) + timedelta(hours=7)
    assert bar["by_log"] is True
    assert bar["open_spans"] == spans  # the timeline draws the rest in these stretches only, not across the day


def test_a_guess_holds_while_a_tick_observes_and_none_is_made_up_before_the_first(monkeypatch) -> None:
    """Seen live: every tick forgets its last plan while it observes; a page drawn then fell back to the flat
    hour stored with the task ("takes longer than estimated (07:37)")."""
    from app.services.conductor import engine

    start = NOW - timedelta(hours=5)
    s = state([], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),),
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (int(20 * 3600 * 75e6), 1)})  # fmt: skip
    engine.reset()
    try:
        engine._set_last((type("O", (), {"state": s})(), []))
        engine._set_last(None)  # the next tick observes
        assert engine.last() is None and engine.last_state() is s
        bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
               "start": start, "src_host": DS_A[0], "expected_end": start + timedelta(hours=1)}  # fmt: skip
        dryrun._guess_running([bar])
        assert bar["expected_end"] == start + timedelta(hours=20)
        engine.reset()  # right after a start: no state yet
        stale = bar | {"expected_end": start + timedelta(hours=1)}
        verify = stale | {"kind": "verify"}
        dryrun._guess_running([stale, verify])
        assert stale["expected_end"] is None and verify["expected_end"] == start + timedelta(hours=1)
    finally:
        engine.reset()


def test_a_running_backup_ends_when_its_own_log_says(monkeypatch) -> None:
    """Seen live: the guest's tile said "until tomorrow 05:03" from the backup's log (a full read, far slower
    than usual), the Run tab's bar "≈ until 19:17" from the earlier runs."""
    import time

    from app.services import proxmox_progress

    start, eta = NOW - timedelta(minutes=30), NOW + timedelta(hours=10)
    monkeypatch.setattr(proxmox_progress, "_cache", {7: (time.monotonic(), {103: {"percent": 4, "eta": eta}}, True)})
    bar = {"kind": "backup", "end": None, "lane": "node:n1", "group": "vm/103", "start": start,
           "expected_end": start + timedelta(minutes=43)}  # fmt: skip
    no_pace = bar | {"group": "vm/104"}  # nothing read of it yet: the guess stays
    other = bar | {"lane": "ds:pbs-a:tank", "cluster_id": 8}  # another cluster's on a shared datastore: not this vm/103
    done = bar | {"end": NOW}
    # Seen live: Backup Sentinel's own running backup is drawn on its datastore's lane and kept the old guess
    own = bar | {"lane": "ds:pbs-a:tank", "cluster_id": 7}
    real = [bar, no_pace, other, done, own]
    dryrun._measure_backups(real, 7, NOW)
    assert bar["expected_end"] == eta and bar["by_log"] is True
    assert own["expected_end"] == eta and own["by_log"] is True
    assert all(b["expected_end"] == start + timedelta(minutes=43) and "by_log" not in b for b in (no_pace, other, done))
    # read too long ago: nothing is claimed from it
    monkeypatch.setattr(proxmox_progress, "_cache", {7: (time.monotonic() - 9999, {104: {"eta": eta}}, True)})
    dryrun._measure_backups([no_pace], 7, NOW)
    assert "by_log" not in no_pace


def test_before_its_log_gives_a_pace_a_running_backup_is_guessed_from_what_is_to_back_up(monkeypatch) -> None:
    """A large guest logs its first percent after a long while; the log says at once how much is dirty. That
    over the pace of the guest's earlier backups - not the duration of its last run, which had far less."""
    import time

    from app import db
    from app.services import proxmox_progress

    start = NOW - timedelta(minutes=2)
    live = {103: {"percent": 0, "target_bytes": 7200 * GB, "started_at": start},
            104: {"percent": 0, "target_bytes": 3600 * GB, "started_at": start},
            105: {"percent": 0, "started_at": start}}  # fmt: skip
    monkeypatch.setattr(proxmox_progress, "_cache", {7: (time.monotonic(), live, True)})
    asked = []

    def paces(cluster_id, since):
        asked.append(cluster_id)
        return [{"vmid": 103, "throughput_bps": 9 * GB}, {"vmid": 103, "throughput_bps": 2 * GB},
                {"vmid": 103, "throughput_bps": GB}, {"vmid": 200, "throughput_bps": 2 * GB}]  # fmt: skip

    monkeypatch.setattr(db, "backup_paces", paces)
    bars = [{"kind": "backup", "end": None, "lane": "node:n1", "group": f"vm/{i}", "start": start,
             "expected_end": start + timedelta(minutes=43)} for i in (103, 104, 105)]  # fmt: skip
    dryrun._measure_backups(bars, 7, NOW)
    # its own median pace (2 GB/s): 7200 GB take an hour; a guess, not the log's pace
    assert bars[0]["expected_end"] == start + timedelta(hours=1) and "by_log" not in bars[0]
    assert bars[1]["expected_end"] == start + timedelta(minutes=30)  # no run of its own: the cluster's median
    assert bars[2]["expected_end"] == start + timedelta(minutes=43)  # no size in the log yet: what it has
    assert asked == [7]  # read once


# The logs of two pulls of one guest aborted at their window's end (line shapes as the PBS API hands them out).
_RUN_1 = (
    "2026-12-06T06:37:02+01:00: re-sync snapshot vm/100/2026-12-02T18:43:01Z",
    "2026-12-06T06:37:02+01:00: [vm/100]: 2026-12-02T18:43:01Z/qemu-server.conf.blob: sync archive",
    "2026-12-06T06:37:02+01:00: [vm/100]: 2026-12-02T18:43:01Z/drive-scsi3.img.fidx: sync archive",
    "2026-12-06T11:30:00+01:00: [vm/100]: 2026-12-02T18:43:01Z/drive-scsi3.img.fidx: downloaded 90 GiB (60 MiB/s)",
    "2026-12-06T11:30:00+01:00: [vm/100]: 2026-12-02T18:43:01Z/drive-scsi2.img.fidx: sync archive",
    "2026-12-07T07:00:00+01:00: TASK ERROR: sync aborted",
)
_RUN_2 = (
    "2026-12-07T18:31:00+01:00: re-sync snapshot vm/100/2026-12-02T18:43:01Z",
    "2026-12-07T18:31:00+01:00: [vm/100]: 2026-12-02T18:43:01Z/drive-scsi2.img.fidx: sync archive",
    "2026-12-08T02:00:00+01:00: [vm/100]: 2026-12-02T18:43:01Z/drive-scsi2.img.fidx: downloaded 95 GiB (60 MiB/s)",
    "2026-12-08T02:00:00+01:00: [vm/100]: 2026-12-02T18:43:01Z/drive-scsi1.img.fidx: sync archive",
    "2026-12-08T07:00:00+01:00: TASK ERROR: sync aborted",
)
_OLD = int(datetime(2026, 12, 2, 18, 43, 1, tzinfo=UTC).timestamp())
_NEW = int(datetime(2026, 12, 6, 18, 35, 42, tzinfo=UTC).timestamp())


def test_an_ended_pulls_log_names_what_it_fetched_volume_by_volume() -> None:
    from app.services import pbs

    first = pbs.pull_fetched(_RUN_1)
    assert first == [
        {"snapshot": _OLD, "archive": "drive-scsi3.img.fidx", "bytes": 90 * 1024**3, "rate": 60 * 1024**2,
         "done": True},
        {"snapshot": _OLD, "archive": "drive-scsi2.img.fidx", "bytes": 0, "rate": 0, "done": False},
    ]  # fmt: skip
    assert pbs.pull_fetched([]) == []


def test_what_earlier_pulls_left_at_the_target_is_told_apart() -> None:
    """Seen live 2026-12-08: two runs aborted at the window's end had fetched four of six volumes of one
    snapshot; the third run pulled a NEWER snapshot, and the page said all six were open, none at the target."""
    from app.services import pbs

    rows = [{"pull_fetched": pbs.pull_fetched(_RUN_1)}, {"pull_fetched": pbs.pull_fetched(_RUN_2)}]
    earlier = dryrun.earlier_fetched(rows, _NEW)
    assert {n: (e["snapshot"], e["done"]) for n, e in earlier.items()} == {
        "drive-scsi3.img.fidx": (_OLD, True),
        "drive-scsi2.img.fidx": (_OLD, True),  # aborted in it in the first run, through in the second
        "drive-scsi1.img.fidx": (_OLD, False),
    }
    # the same snapshot pulled again: what is whole there is at the target (its index), not "an older state"
    assert set(dryrun.earlier_fetched(rows, _OLD)) == {"drive-scsi1.img.fidx"}


def test_a_resumed_pull_takes_its_pace_from_the_volumes_the_runs_before_fetched_whole(monkeypatch) -> None:
    """Seen live 2026-12-08: the resumed pull was of a newer snapshot and fetched every volume again, at the
    pace the runs before had (the line's guess said otherwise). Nothing says "only what changed" any more."""
    from app.i18n import set_language
    from app.services import pbs, pbs_activity
    from app.services.conductor import timeline_view as tv

    start = NOW - timedelta(hours=1)
    gib = 1024**3
    disks = {f"drive-scsi{i}.img.fidx": 100 * gib for i in (3, 2, 1, 0)}
    s = state([], tasks=(Task("sync", DS_B, "", "vm/100", "", DS_A, start, True),),
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (400 * gib, 1)},
              pull_run_s={GROUP_B: 1800})  # fmt: skip
    rows = [{"pull_fetched": pbs.pull_fetched(_RUN_1)}, {"pull_fetched": pbs.pull_fetched(_RUN_2)}]
    bar = {"kind": "sync", "end": None, "group": "vm/100", "host": DS_B[0], "store": DS_B[1], "ns": "",
           "start": start, "src_host": DS_A[0], "upid": "UPID:pull", "archive_sizes": disks,
           "archives_there": set(), "archives_earlier": dryrun.earlier_fetched(rows, _NEW)}  # fmt: skip
    live = {"archive": "drive-scsi3.img.fidx", "since": start, "done": []}
    monkeypatch.setattr(pbs_activity, "pull", lambda upid: live)
    dryrun.running_end(bar, s)
    basis = bar["guess_basis"]
    assert basis["measured"] is True and basis["disks_open"] == 4
    per_disk = 100 * gib * ((90 + 95) * gib / (60 * 1024**2)) / (200 * gib)
    # the volume it is on has taken longer than a whole fetch already: nothing counted for it any more
    assert basis["left_disks"] == pytest.approx(3 * per_disk)
    set_language("de")
    text = "\n".join(tv.pull_basis_lines(basis) + tv.pull_live_lines(live, UTC, NOW))
    assert "scsi3: ⟦? run⟧ seit " in text and "gleicht ab" not in text and "nicht aktuell" not in text


def test_a_running_verifys_head_carries_its_counter_as_pbs_counts_it() -> None:
    """At the right of the task's head: what the task really checks, else the count of its log; none for a GC."""
    task = {"kind": "verify", "store": "s", "worker_type": "verify", "target": "vm/100",
            "started": NOW - timedelta(minutes=30)}  # fmt: skip
    counted = task | {"progress": {"unit": "snapshots", "done": 1, "total": 9, "checked": {"done": 3, "total": 4}}}
    assert activity._task_head(counted, NOW, False).split(" ‖ ")[1].startswith("3 von 4 Sicherungen · seit ")
    logged = task | {"progress": {"done": 5, "total": 12}}
    assert activity._task_head(logged, NOW, False).split(" ‖ ")[1].startswith("5 von 12 Gruppen · seit ")
    assert " ‖ seit " in activity._task_head(task | {"progress": {}}, NOW, False)
    assert " ‖ seit " in activity._task_head(task | {"kind": "gc", "progress": {"done": 1, "total": 2}}, NOW, False)
