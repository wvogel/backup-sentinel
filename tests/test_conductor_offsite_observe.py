"""Stage 4: the observation sees Backup Sentinel's own pulls (offsite_observe.apply, pure; observer._sync_history)."""

from dataclasses import replace
from datetime import timedelta

from conductor_factories import DS_A, DS_B, NOW, guest, state

from app.services.conductor import observer, offsite_observe
from app.services.conductor.model import Task

JOB = "bs-pull-0123456789abcdef-0"
GROUP = (*DS_B, "", "vm/100")
TOKENS = frozenset({"backup-sentinel@pbs!main-collector"})


def own(**kw):
    row = {"id": 1, "kind": "sync", "pbs_host": DS_B[0], "store": DS_B[1], "ns": "", "grp": "vm/100",
           "upid": "UPID:own:1", "started_at": NOW - timedelta(hours=1), "ended_at": None, "ok": None,
           "detail": "", "route_id": 1, "job_id": JOB}  # fmt: skip
    row.update(kw)
    return row


def slot(**kw):
    row = {"job_id": JOB, "route_id": 1, "pbs_host": DS_B[0], "store": DS_B[1], "slot": 0, "ns": "",
           "remote_ns": "", "grp": "vm/100", "owner": "root@pam", "prepared_at": NOW - timedelta(minutes=10),
           "created_at": NOW - timedelta(days=1)}  # fmt: skip
    row.update(kw)
    return row


def running(upid, *, job_id=JOB, started=NOW - timedelta(minutes=5), ours=False, group="", ns=""):
    return Task("sync", DS_B, ns, group, "", DS_A, started, ours, upid=upid, job_id=job_id)


def test_an_own_pull_that_just_ended_counts_for_the_cycle() -> None:
    ended = NOW - timedelta(minutes=2)
    s = offsite_observe.apply(state([]), [own(ended_at=ended, ok=True)], [], TOKENS, NOW)  # history empty
    assert s.last_sync[GROUP] == ended
    later = replace(state([]), last_sync={GROUP: NOW - timedelta(days=3)})
    assert offsite_observe.apply(later, [own(ended_at=ended, ok=True)], [], TOKENS, NOW).last_sync[GROUP] == ended


def test_a_running_own_pull_names_its_group() -> None:
    s = state([], tasks=[running("UPID:own:1", ours=True)])
    (t,) = offsite_observe.apply(s, [own()], [], TOKENS, NOW).tasks
    assert (t.group, t.ns, t.ours) == ("vm/100", "", True)


def test_an_unrecorded_run_of_a_slot_job_is_mapped_to_the_slots_group_and_stays_foreign() -> None:
    s = state([], tasks=[running("UPID:lost:9")])
    (t,) = offsite_observe.apply(s, [], [slot()], TOKENS, NOW).tasks
    assert (t.group, t.ours) == ("vm/100", False)
    # a run that started long before the slot was prepared, or of another job, is not the slot's
    early = state([], tasks=[running("UPID:lost:9", started=NOW - timedelta(hours=1))])
    assert offsite_observe.apply(early, [], [slot()], TOKENS, NOW).tasks[0].group == ""
    other = state([], tasks=[running("UPID:x", job_id="s-1234abcd-0001")])
    assert offsite_observe.apply(other, [], [slot()], TOKENS, NOW).tasks[0].group == ""


def test_failed_own_pulls_back_off_and_a_success_gives_the_estimate() -> None:
    rows = [
        own(id=1, upid="UPID:a", started_at=NOW - timedelta(days=2), ended_at=NOW - timedelta(days=2) +
            timedelta(minutes=40), ok=True),
        own(id=2, upid="UPID:b", started_at=NOW - timedelta(hours=3), ended_at=NOW - timedelta(hours=2), ok=False),
    ]  # fmt: skip
    s = offsite_observe.apply(state([]), rows, [], TOKENS, NOW)
    assert s.sync_est_s[GROUP] == 40 * 60
    expected = observer.backoff_until([(r["started_at"], r["ended_at"], r["ok"]) for r in rows])
    assert expected is not None and s.not_before[("sync", GROUP)] == expected


def test_runs_of_own_pull_jobs_never_count_for_the_whole_namespace() -> None:
    g = guest(100, ds=DS_A, offsite=DS_B, route_id=1)
    end = NOW - timedelta(hours=1)
    rows = [
        {"host": DS_B[0], "store": DS_B[1], "ns": "", "group": "", "kind": "sync", "upid": "UPID:p",
         "started": end - timedelta(minutes=30), "ended": end, "ok": True, "job_id": JOB},
        {"host": DS_B[0], "store": DS_B[1], "ns": "", "group": "", "kind": "sync", "upid": "UPID:old",
         "started": NOW - timedelta(days=3), "ended": NOW - timedelta(days=3), "ok": True,
         "job_id": "s-1234abcd-0001"},
    ]  # fmt: skip
    last, _failures = observer._sync_history(observer._History(rows), [g])
    assert last[g.offsite] == NOW - timedelta(days=3)  # the old job's run counts, the own slot job's does not


def test_another_routes_job_into_the_same_namespace_does_not_count_for_this_group() -> None:
    """Two routes copy into one namespace from two datastores: the run of the other route's job neither marks
    this group pulled nor backs it off; a job whose source is unknown counts as before."""
    other_src = (DS_A[0], "store-other")
    g = guest(100, ds=DS_A, offsite=DS_B, route_id=1)
    ok, aborted = NOW - timedelta(days=2), NOW - timedelta(hours=1)
    row = {"host": DS_B[0], "store": DS_B[1], "ns": "", "group": "", "kind": "sync"}
    rows = [
        {**row, "upid": "UPID:own-old", "started": NOW - timedelta(days=9), "ended": NOW - timedelta(days=9),
         "ok": True, "job_id": "s-own"},
        {**row, "upid": "UPID:other", "started": ok, "ended": ok, "ok": True, "job_id": "s-other"},
        {**row, "upid": "UPID:other-fail", "started": aborted, "ended": aborted, "ok": False, "job_id": "s-other"},
    ]  # fmt: skip
    sources = {(DS_B[0], "s-own"): (DS_A[0], DS_A[1]), (DS_B[0], "s-other"): other_src}
    last, failures = observer._sync_history(observer._History(rows), [g], sources)
    assert last[g.offsite] == NOW - timedelta(days=9)
    assert g.offsite not in failures
    last, failures = observer._sync_history(observer._History(rows), [g], {})  # sources unknown: as before
    assert last[g.offsite] == ok and g.offsite in failures


def test_a_pull_jobs_source_is_its_remote_datastore() -> None:
    hosts = {1: DS_A[0], 2: DS_B[0]}
    job = {"pbs_id": 2, "job_id": "s-1", "direction": "pull", "store": DS_B[1], "ns": "", "remote_name": "r",
           "remote_store": DS_A[1], "remote_pbs_id": 1}  # fmt: skip
    unknown = {**job, "job_id": "s-2", "remote_pbs_id": None}
    assert observer.job_sources([job, unknown, {**job, "job_id": "s-3", "direction": "push"}], hosts) == {
        (DS_B[0], "s-1"): (DS_A[0], DS_A[1])
    }


def test_a_run_of_unknown_source_does_not_count_in_a_namespace_fed_from_several_datastores() -> None:
    """A row stored before job ids were (or of a job that is gone): with two sources into the namespace nobody
    knows whose run it was, so no group is marked pulled by it; with one source it counts as ever."""
    one = guest(100, ds=DS_A, offsite=DS_B, route_id=1)
    two = guest(101, ds=(DS_A[0], "store-other"), offsite=DS_B, route_id=2)
    ok = NOW - timedelta(days=1)
    rows = [{"host": DS_B[0], "store": DS_B[1], "ns": "", "group": "", "kind": "sync", "upid": "UPID:x",
             "started": ok, "ended": ok, "ok": True, "job_id": ""}]  # fmt: skip
    last, _failures = observer._sync_history(observer._History(rows), [one, two], {})
    assert last == {}
    last, _failures = observer._sync_history(observer._History(rows), [one], {})
    assert last[one.offsite] == ok


def test_an_own_pull_aborted_at_the_window_end_is_interrupted_until_a_pull_completes() -> None:
    def night(i, **kw):
        start = NOW - timedelta(days=3 - i, hours=6)
        return own(id=i, upid=f"UPID:n{i}", started_at=start, **{"ended_at": start + timedelta(hours=8), **kw})

    first = night(1, ok=None, detail="aborted: window_end: interrupted by signal")
    second = night(2, ok=None, detail="aborted: window_end: interrupted by signal")
    s = offsite_observe.apply(state([]), [first, second], [], TOKENS, NOW)
    assert s.interrupted_pulls == {GROUP: first["ended_at"]}  # since the streak's first abort
    assert (s.last_sync, s.sync_est_s) == ({}, {})
    done = night(3, ok=True)
    assert offsite_observe.apply(state([]), [first, second, done], [], TOKENS, NOW).interrupted_pulls == {}
    # PBS finished it before the abort landed: a completed pull
    finished = night(2, ok=True, detail="aborted: window_end")
    assert offsite_observe.apply(state([]), [first, finished], [], TOKENS, NOW).interrupted_pulls == {}
    # another end after the aborts (failed, stopped) ends the streak too; a new abort starts a new one
    failed = night(2, ok=False, detail="sync failed")
    assert offsite_observe.apply(state([]), [first, failed], [], TOKENS, NOW).interrupted_pulls == {}
    again = night(3, ok=None, detail="aborted: window_end")
    assert offsite_observe.apply(state([]), [first, failed, again], [], TOKENS, NOW).interrupted_pulls == {
        GROUP: again["ended_at"]
    }
    # an abort sent but not settled yet already counts (no end yet: its start)
    open_ = own(id=4, upid="UPID:n4", detail="aborted: window_end")
    assert offsite_observe.apply(state([]), [open_], [], TOKENS, NOW).interrupted_pulls == {GROUP: open_["started_at"]}


def test_a_pull_that_copied_nothing_does_not_use_up_the_cycle_once_a_snapshot_became_pullable() -> None:
    # Seen live (v4.34.0): a guest keeping one snapshot was pulled between its evening backup and the verify of
    # it. PBS found "no new data to pull" (the new snapshot was not verified yet, the one before pruned), the task
    # ended OK and counted as the cycle's pull: the copy stayed 13 days old with a verified snapshot waiting.
    from conductor_factories import vsnap

    g = guest(100, offsite=DS_B, route_id=1)
    source = (*DS_A, "", "vm/100")
    ended = NOW - timedelta(hours=2)
    empty = own(ended_at=ended, ok=True, pull_fetched=[])
    old = vsnap(NOW - timedelta(days=11), verified=NOW - timedelta(days=11))

    def last(snaps, row=empty):
        return offsite_observe.apply(state([g], snaps={source: snaps}), [row], [], TOKENS, NOW).last_sync.get(GROUP)

    # nothing became pullable since: the empty pull stands for the cycle (no pull every minute)
    assert last((old,)) == ended
    unverified = vsnap(NOW - timedelta(hours=3), verified=None)
    assert last((old, unverified)) == ended
    # the snapshot it passed over was verified after it, or a newer verified one came: the pull is owed again
    assert last((old, vsnap(NOW - timedelta(hours=3), verified=NOW - timedelta(hours=1)))) is None
    assert last((old, vsnap(NOW - timedelta(hours=1), verified=NOW - timedelta(minutes=30)))) is None
    # a pull that fetched something, or whose log was not read yet, counts as before
    fetched = own(ended_at=ended, ok=True, pull_fetched=[{"archive": "drive-scsi0.img.fidx", "bytes": 1, "done": True}])
    late = (old, vsnap(NOW - timedelta(hours=1), verified=NOW - timedelta(minutes=30)))
    assert last(late, fetched) == ended
    assert last(late, own(ended_at=ended, ok=True)) == ended
    # and an empty pull's few seconds are no estimate of the group's next pull
    s = offsite_observe.apply(state([g], snaps={source: (old,)}), [empty], [], TOKENS, NOW)
    assert s.sync_est_s.get(GROUP) != int((ended - empty["started_at"]).total_seconds())
