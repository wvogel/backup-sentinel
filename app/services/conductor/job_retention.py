"""What today's PBS prune jobs keep per namespace, and whether Sentinel would keep less (pure: no DB, no
network, no clock).

Used by the takeover checklist (app.services.conductor.readiness `inspect_datastore`): before Sentinel
disables the prune jobs of a datastore it compares, per namespace, the retention the jobs apply today with
the one Sentinel would apply, and adopts the jobs' retention where Sentinel has no setting of its own.

Rules (PBS 4.2, seen live; docs/conductor-pbs-api.md (g)):
- a prune job covers its `ns` (absent = the root) and the namespaces below it down to `max-depth`
  (absent = full depth); a job without `ns` covers the whole store;
- a job without any `keep-*` prunes nothing ("keeps everything");
- several jobs covering one namespace: the most generous value per keep option (a job that keeps
  everything wins);
- Sentinel is STRICTER than today when, for any keep option the job has, Sentinel's value is lower or
  absent, or when nothing is pruned today (no job, or a job that keeps everything) and Sentinel would prune
  at all. Sentinel keeping everything (no retention, "do not prune") is never stricter.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from app.services.conductor.prefill import KEEP_KEYS

FULL_DEPTH = 7  # PBS's MAX_NAMESPACE_DEPTH: max-depth absent = every level below

NONE, ALL, KEEP = "none", "all", "keep"  # no job covers it / a covering job keeps everything / keep values


@dataclass(frozen=True)
class Today:
    """What the enabled prune jobs do to one namespace today."""

    kind: str  # NONE | ALL | KEEP
    keep: Mapping[str, int]  # the merged keep values (KEEP only)
    jobs: tuple[str, ...]  # ids of the covering jobs


def _depth(ns: str) -> int:
    return len([part for part in ns.split("/") if part])


def keep_of(job: Mapping[str, Any]) -> dict[str, int]:
    """The keep-* values of a job configuration row (whole numbers >= 1 only, in KEEP_KEYS order)."""
    keep = {}
    for key in KEEP_KEYS:
        value = job.get(key)
        if isinstance(value, bool):
            continue
        try:
            number = int(value) if value is not None else 0
        except (TypeError, ValueError):
            continue
        if number >= 1:
            keep[key] = number
    return keep


def max_depth_of(job: Mapping[str, Any]) -> int:
    value = job.get("max-depth")
    if value is None or value == "":
        return FULL_DEPTH
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return FULL_DEPTH


def covers(job: Mapping[str, Any], ns: str) -> bool:
    """Whether a prune job's namespace and max-depth reach `ns`."""
    root = str(job.get("ns") or "")
    if root and ns != root and not ns.startswith(root + "/"):
        return False
    return _depth(ns) - _depth(root) <= max_depth_of(job)


def today(jobs: Iterable[Mapping[str, Any]], ns: str) -> Today:
    """The retention today's jobs (enabled and scheduled, the caller filters) apply to `ns`."""
    covering = [job for job in jobs if covers(job, ns)]
    ids = tuple(str(job.get("id")) for job in covering)
    if not covering:
        return Today(NONE, {}, ids)
    keeping_all = tuple(str(job.get("id")) for job in covering if not keep_of(job))
    if keeping_all:  # the jobs that keep everything are the reason
        return Today(ALL, {}, keeping_all)
    merged: dict[str, int] = {}
    for job in covering:
        keep = keep_of(job)
        for key, value in keep.items():
            merged[key] = max(merged.get(key, 0), value)
    return Today(KEEP, {k: merged[k] for k in KEEP_KEYS if k in merged}, ids)


def stricter(now: Today, sentinel: Mapping[str, int] | None) -> bool:
    """Whether Sentinel's retention (None or {} = it prunes nothing) would keep less than today's jobs."""
    if not sentinel:
        return False
    if now.kind in (NONE, ALL):
        return True
    return any(sentinel.get(key) is None or sentinel[key] < value for key, value in now.keep.items())


def merge(found: Iterable[Today]) -> Today:
    """The most generous of several namespaces' retentions (a pull root and the sub-namespaces its offsite
    retention covers): any that prunes nothing (no job, or a job that keeps everything) makes the whole keep
    everything; else the largest value per keep option."""
    found = list(found)
    ids = tuple(dict.fromkeys(job for now in found for job in now.jobs))
    loose = [now for now in found if now.kind != KEEP]
    if loose:
        return Today(loose[0].kind, {}, tuple(dict.fromkeys(job for now in loose for job in now.jobs)))
    merged: dict[str, int] = {}
    for now in found:
        for key, value in now.keep.items():
            merged[key] = max(merged.get(key, 0), value)
    return Today(KEEP, {k: merged[k] for k in KEEP_KEYS if k in merged}, ids)


def has_own(row: Mapping[str, Any] | None) -> bool:
    """Whether a namespace row carries a retention of its own: a daily or weekly row (an offsite row is
    stored as both) or "do not prune"."""
    return bool(row and (row.get("retention_daily") or row.get("retention_weekly") or row.get("no_prune")))


def follows(ns: str, roots: Iterable[str], direct: Iterable[str]) -> str | None:
    """The pull root whose offsite retention a namespace follows: the nearest root above it, when the
    namespace is no root itself and no guest backs up into it directly; else None."""
    roots, direct = set(roots), set(direct)
    if ns in roots or ns in direct:
        return None
    above = [r for r in roots if (r == "" and ns != "") or ns.startswith(r + "/")]
    return max(above, key=len) if above else None


# --- PVE's own retention (task 9c, A8/A9) ---------------------------------------------------------
#
# After each vzdump PVE prunes that guest's group on the PBS by the backup job's `prune-backups`, else the
# storage's (`prune-backups`, legacy `maxfiles` = keep-last). Every rule that runs on a group prunes on its
# own: a snapshot survives only if EVERY rule keeps it. Two rules can be ordered only when one provably keeps
# a superset of the other: the same keep options, each value >= (PBS counts a period only once over the
# options, so with different options no general order exists).


def parse_pve(text: str | None) -> dict[str, int] | None:
    """A PVE retention (`keep-daily=7,keep-last=3`, `keep-all=1`, `maxfiles=4`) as keep values; None = PVE
    does not prune (empty, keep-all=1, maxfiles=0) or the text cannot be read (then nothing is claimed)."""
    items: dict[str, str] = {}
    for part in str(text or "").split(","):
        key, sep, value = part.strip().partition("=")
        if sep:
            items[key.strip()] = value.strip()
    if items.get("keep-all") in ("1", "true"):
        return None
    try:
        if "maxfiles" in items and not any(k in items for k in KEEP_KEYS):
            files = int(items["maxfiles"])
            return {"keep-last": files} if files > 0 else None
        keep = {k: int(items[k]) for k in KEEP_KEYS if k in items}
    except ValueError:
        return None
    keep = {k: v for k, v in keep.items() if v >= 1}
    return keep or None


# --- which rule decides: a simulation (task 9c, fix round 1) -------------------------------------------------
#
# Comparing rules option by option says "not comparable" almost always (PVE `keep-last 3` vs a PBS job `keep-daily
# 30, keep-monthly 6`). The question is concrete: what is kept? So: simulate PBS's prune selection on a regular
# history (one snapshot a day, or a week) for each rule alone and for all of them together.


def _period(option: str, at: datetime) -> tuple:
    if option == "keep-hourly":
        return (at.year, at.month, at.day, at.hour)
    if option == "keep-daily":
        return (at.year, at.month, at.day)
    if option == "keep-weekly":
        iso = at.isocalendar()
        return (iso[0], iso[1])
    if option == "keep-monthly":
        return (at.year, at.month)
    return (at.year,)


def kept(times: Iterable[datetime], keep: Mapping[str, int], tz: tzinfo = UTC) -> set[datetime]:
    """The snapshots a PBS prune with `keep` leaves of `times` (no keep option: all of them).

    Follows PBS's selection (`pbs-datastore` prune: `compute_prune_info` / `mark_selections`, as the PBS
    documentation "Prune" describes it): newest first; keep-last N keeps the N newest; then each of keep-hourly,
    -daily, -weekly (ISO week), -monthly, -yearly in this order keeps the newest snapshot of each of its next N
    periods, skipping every snapshot already kept and every period that already holds a kept one (so each option
    only reaches past what the earlier ones cover); periods are taken in `tz`. Cross-checked against
    tests/fake_pbs.py (`_marks`) on random sets. Protected snapshots and snapshots from the future are not modelled."""
    order = sorted(set(times), reverse=True)
    if not keep:
        return set(order)
    marked: set[datetime] = set(order[: max(0, int(keep.get("keep-last", 0)))])
    for option in KEEP_KEYS[1:]:
        count = int(keep.get(option, 0))
        if count <= 0:
            continue
        local = {t: t.astimezone(tz) for t in order}
        covered = {_period(option, local[t]) for t in order if t in marked}
        chosen: set[tuple] = set()
        for t in order:
            if t in marked:
                continue
            period = _period(option, local[t])
            if period in covered or period in chosen:
                continue
            if len(chosen) >= count:
                break
            chosen.add(period)
            marked.add(t)
    return marked


def survivors(times: Iterable[datetime], keeps: Iterable[Mapping[str, int]], tz: tzinfo = UTC) -> set[datetime]:
    """What is left when every rule prunes the same group: each prunes what the others left, again and again,
    until nothing changes (a fixed point)."""
    left = set(times)
    rules = [k for k in keeps if k]
    while True:
        before = len(left)
        for keep in rules:
            left = kept(left, keep, tz)
        if len(left) == before:
            return left


HISTORY_YEARS = 11  # long enough for every option in play (keep-yearly 10 needs ten years back)


def history(now: datetime, cadence: str, tz: tzinfo = UTC) -> list[datetime]:
    """A regular history up to `now`: one snapshot a day (daily guests) or a week (weekly guests), newest first,
    HISTORY_YEARS long. The time of day is `now`'s; the newest is `now` itself."""
    step = timedelta(days=7 if cadence == "weekly" else 1)
    count = (HISTORY_YEARS * 366) // step.days + 1
    return [now - i * step for i in range(count)]


@dataclass(frozen=True)
class Kept:
    count: int
    oldest: datetime | None  # the oldest snapshot kept (None: nothing)
    everything: bool = False  # the rule keeps everything (does not prune)


@dataclass(frozen=True)
class Simulated:
    """`verdict`: "decisive" (what is left is exactly what PVE alone keeps, and less than the other rules keep),
    "laxer" (PVE has no effect: what is left is exactly what the other rules keep), "both" (only what both keep).
    `pbs` None: no PBS job prunes there; `sentinel` None: Sentinel's retention is not in force there."""

    pve: Kept
    pbs: Kept | None
    sentinel: Kept | None
    combined: Kept
    verdict: str
    others_prune: bool


def _summary(found: set[datetime], everything: bool = False) -> Kept:
    return Kept(len(found), min(found) if found else None, everything)


def simulate(
    pve: Mapping[str, int],
    pbs: list[Mapping[str, int]],
    sentinel: Mapping[str, int] | None,
    now: datetime,
    cadence: str,
    tz: tzinfo = UTC,
) -> Simulated:
    """Which rule decides in a namespace for one cadence: PVE's retention, the PBS prune jobs covering it (all
    of them run), and Sentinel's resolved retention (None: not in force) - each alone, and all together."""
    times = history(now, cadence, tz)
    pruning = [k for k in pbs if k]
    pve_set = kept(times, pve, tz)
    pbs_set = survivors(times, pruning, tz) if pruning else None
    sentinel_set = kept(times, sentinel, tz) if sentinel else None
    others = survivors(times, [*pruning, *([sentinel] if sentinel else [])], tz)
    combined = survivors(times, [pve, *pruning, *([sentinel] if sentinel else [])], tz)
    others_prune = bool(pruning or sentinel)
    if others_prune and combined == others:
        verdict = "laxer"
    elif combined == pve_set and len(pve_set) < len(others):
        verdict = "decisive"
    else:
        verdict = "both"
    return Simulated(
        _summary(pve_set),
        _summary(pbs_set) if pbs_set is not None else None,
        (_summary(sentinel_set) if sentinel_set is not None else (Kept(0, None, True) if sentinel == {} else None)),
        _summary(combined),
        verdict,
        others_prune,
    )
