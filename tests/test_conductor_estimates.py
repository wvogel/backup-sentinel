"""Estimates by size: a verify from what it reads and the datastore's pace, a first pull from the newest
snapshot's size and its share of the line. Pure."""

from dataclasses import replace
from datetime import timedelta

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
    assert estimates.open_bytes(snaps) == int(40 * GB + 0.05 * 20 * GB)
    assert estimates.open_bytes(snaps[:1]) is None  # nothing open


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
    assert estimates.line_share(running, lines | {"pbs-a": 100}, "pbs-b", "pbs-a", 600) == 50_000_000
    assert estimates.line_share([], {}, "pbs-b", "pbs-a", 600, {"pbs-b": 1}) == 300_000_000  # one started beside it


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
    monkeypatch.setattr(engine, "last", lambda: (type("O", (), {"state": s})(), []))
    monkeypatch.setattr(proposal_store, "pbs_hosts", lambda: {5: DS_A[0]})
    task = {"kind": "verify", "store": DS_A[1], "worker_type": "verify", "target": "vm/100",
            "started": NOW - timedelta(minutes=30), "progress": {}}  # fmt: skip
    lines = activity.task_lines(task, NOW, False, guess=activity._guesser(5))
    assert lines[1:] == [" • ≈ done 22:30"]  # 720 GB at 10 s per GB = 2 h after its start (20:30 local)
    one = task | {"target": f"vm/100/{int(at.timestamp()):08X}"}
    assert activity.task_lines(one, NOW, False, guess=activity._guesser(5))[1:] == [" • ≈ done 21:30"]
    late = task | {"started": NOW - timedelta(hours=3)}
    assert "takes longer than estimated" in activity.task_lines(late, NOW, False, guess=activity._guesser(5))[1]
    assert activity.task_lines(task, NOW, False)[1:] == [" • no progress reported yet"]  # nothing to guess from


def test_every_running_verify_and_first_pull_is_guessed_again_by_size(monkeypatch) -> None:
    """Seen live: tasks started before the rule kept their flat hour ("takes longer than estimated")."""
    from app.services.conductor import engine

    start = NOW - timedelta(minutes=30)
    pulls = (Task("sync", DS_B, "", "vm/100", "", DS_A, start, True), Task("sync", DS_B, "", "vm/7", "", DS_A, start, True))  # fmt: skip
    s = state([], tasks=pulls, verify_rate={DS_A: 10 / GB}, verify_est_bytes={GROUP_A: 720 * GB},
              line_mbit={"pbs-a": 600, "pbs-b": 600}, sync_est_basis={GROUP_B: (90 * GB, 200_000_000)},
              pull_factor={DS_B: 0.5})  # fmt: skip
    monkeypatch.setattr(engine, "last", lambda: (type("O", (), {"state": s})(), []))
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
    # two pulls share 600 Mbit/s (itself among them): 90 GB at 300 Mbit/s, half of that by experience
    assert pull_["expected_end"] == start + timedelta(seconds=int(90 * GB * 8 / 300_000_000 * 0.5))
    assert [b["expected_end"] for b in (again, unknown, done)] == [start + timedelta(hours=1)] * 3
