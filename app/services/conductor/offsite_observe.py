"""What the observer adds for Backup Sentinel's own pulls (stage 4): called once at the end of every observation.

PBS records a sync job run per NAMESPACE (`syncjob`, worker id without a group), so on its own the observation
cannot tell which group one of Backup Sentinel's pull slot jobs is pulling, nor that a group was pulled this cycle
before the hourly task-history sync stored it. This fills that in from Backup Sentinel's own records:

(a) a running sync with an own UPID names the own row's group;
(b) a running sync of a pull slot job (its `job_id`) that started after the slot was prepared (2 minutes
    slack) names the slot's group - also when the run was never recorded (crash between run and record): it
    stays foreign (`ours=False`), so it occupies the group and the line and is never aborted;
(c) the end of the latest successful own pull counts as the group's last pull (`last_sync`) - except one that
    copied nothing (`pull_fetched` read and empty) once a source snapshot became pullable after it: that pull
    was too early (the new snapshot not verified yet), and the cycle's pull is still owed;
(d) failed own pulls back off (`not_before["sync", group]`, observer.backoff_until);
(e) the duration of the latest successful own pull is the group's estimate (`sync_est_s`);
(f) an own pull still open (not settled yet, or of unknown outcome) holds its group (`not_before["sync",
    group]` a minute ahead, renewed every observation while it is open): never planned twice. Its line and
    ends it occupies only while observer._unsettled_own says so (5 minutes after it ended);
(g) a group whose latest own pull was aborted at the window end, with no pull completed since, is an
    interrupted pull (`interrupted_pulls`: since the streak's first abort) - the planner resumes it first.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from app.services.conductor import estimates
from app.services.conductor.model import GroupKey, State, Task
from app.services.conductor.settings import LINE_MBIT

SLACK = timedelta(minutes=2)
OPEN_HOLD = timedelta(minutes=1)  # (f): renewed every observation while the own pull is open
# (g) conductor_tasks.detail of an own pull aborted at the window end (executor.ABORT_PREFIX + the planner's reason;
# literal: the executor imports the observer).
WINDOW_END_DETAIL = "aborted: window_end"


def _key(row: Mapping[str, Any]) -> GroupKey:
    return (row["pbs_host"], row["store"], row["ns"] or "", row["grp"] or "")


def _slot_task(t: Task, slots: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for slot in slots:
        prepared = slot.get("prepared_at")
        if (
            t.job_id
            and t.job_id == slot["job_id"]
            and slot.get("grp")
            and prepared is not None
            and t.ds == (slot["pbs_host"], slot["store"])
            and t.started >= prepared - SLACK
        ):
            return slot
    return None


def _pullable_since(state: State, offsite: GroupKey, since: datetime) -> bool:
    """A source snapshot of the group became pullable after `since`: finished, encrypted and verified, and either
    taken or verified after it (a snapshot a pull passed over as unverified counts once its verify ended)."""
    for g in state.guests:
        if g.offsite != offsite or g.target is None:
            continue
        for s in state.snaps.get(g.target, ()):
            if s.ended is not None and s.encrypted and s.verified is not None and max(s.time, s.verified) > since:
                return True
    return False


def apply(
    state: State,
    own_rows: Iterable[Mapping[str, Any]],
    slots: Iterable[Mapping[str, Any]],
    token_ids: frozenset[str],
    now: datetime,
) -> State:
    """The state with Backup Sentinel's own pulls laid in (see the module docstring). `token_ids` (Backup Sentinel's
    tokens) is kept for the logs of the caller; a slot job is Backup Sentinel's by its id and MARK, whoever ran it."""
    from app.services.conductor.observer import backoff_until  # the observer imports this module

    pulls = [r for r in own_rows if r["kind"] == "sync"]
    slots = list(slots)
    by_upid = {r["upid"]: r for r in pulls if r["upid"]}
    tasks = []
    for t in state.tasks:
        if t.kind == "sync" and t.upid in by_upid:
            row = by_upid[t.upid]
            t = replace(t, ns=row["ns"] or "", group=row["grp"] or "")
        elif t.kind == "sync" and not t.group and (slot := _slot_task(t, slots)) is not None:
            t = replace(t, ns=slot["ns"] or "", group=slot["grp"], ours=False)
        tasks.append(t)
    last_sync = dict(state.last_sync)
    sync_est = dict(state.sync_est_s)
    not_before = dict(state.not_before)
    runs: dict[GroupKey, list[tuple[datetime, datetime | None, bool | None]]] = {}
    for row in sorted(pulls, key=lambda r: r["started_at"]):
        if not row["grp"]:
            continue
        key = _key(row)
        runs.setdefault(key, []).append((row["started_at"], row["ended_at"], row["ok"]))
        if row["ok"] and row["ended_at"] is not None:
            # A pull whose log names no volume copied nothing ("no new data to pull"): its seconds are no
            # estimate, and it stands for the cycle only while nothing became pullable after it (below).
            empty = row.get("pull_fetched") == []
            if empty and _pullable_since(state, key, row["ended_at"]):
                continue
            if key not in last_sync or row["ended_at"] > last_sync[key]:
                last_sync[key] = row["ended_at"]
            if not empty:
                sync_est[key] = max(1, int((row["ended_at"] - row["started_at"]).total_seconds()))
    # A group never pulled: its newest source snapshot over the pull's share of the line (`estimates`)
    factors = estimates.pull_factors(own_rows)
    basis: dict[GroupKey, tuple[int, int]] = {}
    for g in state.guests:
        if g.offsite is None or g.target is None or g.offsite in sync_est:
            continue
        done = [s for s in state.snaps.get(g.target, ()) if s.ended is not None and s.size]
        if not done:
            continue
        size = max(done, key=lambda s: s.time).size
        bps = estimates.line_share(tasks, state.line_mbit, g.offsite[0], g.target[0], LINE_MBIT)
        seconds = estimates.pull_seconds(size, bps, factors.get((g.offsite[0], g.offsite[1])))
        if seconds:
            sync_est[g.offsite], basis[g.offsite] = seconds, (int(size), bps)
    hold = now + OPEN_HOLD
    for row in pulls:
        if row["ended_at"] is None and row["grp"]:
            key = _key(row)
            current = not_before.get(("sync", key))
            not_before[("sync", key)] = hold if current is None else max(current, hold)
    for key, seq in runs.items():
        until = backoff_until(seq)
        if until is not None:
            current = not_before.get(("sync", key))
            not_before[("sync", key)] = until if current is None else max(current, until)
    return replace(state, tasks=tuple(tasks), last_sync=last_sync, sync_est_s=sync_est, not_before=not_before,
                   sync_est_basis=basis, pull_factor=factors, pull_run_s=run_before(pulls),
                   interrupted_pulls=interrupted(pulls))  # fmt: skip


def _window_end_abort(row: Mapping[str, Any]) -> bool:
    """An own pull Backup Sentinel aborted at the window end that did not end OK after all (PBS may finish it before
    the abort lands: then it is a completed pull)."""
    return row["ok"] is not True and str(row.get("detail") or "").startswith(WINDOW_END_DETAIL)


def run_before(pulls: Iterable[Mapping[str, Any]]) -> dict[GroupKey, int]:
    """Offsite group -> the seconds its own pulls aborted at the window end ran since the last one that ended
    otherwise: PBS keeps what they fetched, so that time is done already when the pull resumes. A pull still
    running keeps the streak (it is the resumed one)."""
    out: dict[GroupKey, int] = {}
    for row in sorted(pulls, key=lambda r: (r["started_at"], r.get("id") or 0)):
        if not row["grp"] or row["ended_at"] is None:
            continue
        key = _key(row)
        if _window_end_abort(row):
            out[key] = out.get(key, 0) + max(0, int((row["ended_at"] - row["started_at"]).total_seconds()))
        else:
            out.pop(key, None)
    return out


def interrupted(pulls: Iterable[Mapping[str, Any]]) -> dict[GroupKey, datetime]:
    """(g) offsite group -> the first abort (its end, else its start) of the trailing streak of own pulls aborted
    at the window end: only when the group's LATEST own pull is such an abort. A completed pull - or any other
    end (failed, aborted otherwise, unknown, still running) - ends the streak. Over the own tasks the observer
    reads (HISTORY_DAYS); a longer streak counts from the oldest abort seen."""
    out: dict[GroupKey, datetime] = {}
    for row in sorted(pulls, key=lambda r: (r["started_at"], r.get("id") or 0)):
        if not row["grp"]:
            continue
        key = _key(row)
        if _window_end_abort(row):
            out.setdefault(key, row["ended_at"] or row["started_at"])
        else:
            out.pop(key, None)
    return out
