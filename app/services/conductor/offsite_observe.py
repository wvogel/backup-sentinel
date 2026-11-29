"""What the observer adds for Sentinel's own pulls (stage 4): called once at the end of every observation.

PBS records a sync job run per NAMESPACE (`syncjob`, worker id without a group), so on its own the observation
cannot tell which group one of Sentinel's pull slot jobs is pulling, nor that a group was pulled this cycle
before the hourly task-history sync stored it. This fills that in from Sentinel's own records:

(a) a running sync with an own UPID names the own row's group;
(b) a running sync of a pull slot job (its `job_id`) that started after the slot was prepared (2 minutes
    slack) names the slot's group - also when the run was never recorded (crash between run and record): it
    stays foreign (`ours=False`), so it occupies the group and the line and is never aborted;
(c) the end of the latest successful own pull counts as the group's last pull (`last_sync`);
(d) failed own pulls back off (`not_before["sync", group]`, observer.backoff_until);
(e) the duration of the latest successful own pull is the group's estimate (`sync_est_s`);
(f) an own pull still open (not settled yet, or of unknown outcome) holds its group (`not_before["sync",
    group]` a minute ahead, renewed every observation while it is open): never planned twice. Its line and
    ends it occupies only while observer._unsettled_own says so (5 minutes after it ended).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from app.services.conductor.model import GroupKey, State, Task

SLACK = timedelta(minutes=2)
OPEN_HOLD = timedelta(minutes=1)  # (f): renewed every observation while the own pull is open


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


def apply(
    state: State,
    own_rows: Iterable[Mapping[str, Any]],
    slots: Iterable[Mapping[str, Any]],
    token_ids: frozenset[str],
    now: datetime,
) -> State:
    """The state with Sentinel's own pulls laid in (see the module docstring). `token_ids` (Sentinel's
    tokens) is kept for the logs of the caller; a slot job is Sentinel's by its id and MARK, whoever ran it."""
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
            if key not in last_sync or row["ended_at"] > last_sync[key]:
                last_sync[key] = row["ended_at"]
            sync_est[key] = max(1, int((row["ended_at"] - row["started_at"]).total_seconds()))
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
    return replace(state, tasks=tuple(tasks), last_sync=last_sync, sync_est_s=sync_est, not_before=not_before)
