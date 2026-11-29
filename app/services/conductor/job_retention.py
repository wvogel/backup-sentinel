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
