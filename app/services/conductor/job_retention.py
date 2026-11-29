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
- Sentinel is STRICTER than today when nothing is pruned today (no job, or a job that keeps everything) and
  Sentinel would prune at all, or when it is not shown to keep at least what today's jobs keep (`loses`).
  PBS's prune is NOT monotone in its options: a snapshot one option marks REMOVE is skipped by every later
  option, so "a value >= in every option, or more options" does NOT mean "keeps a superset" (`{keep-monthly 5}`
  -> `{keep-monthly 5, keep-weekly 1}` can delete the only snapshot of a month). Not stricter is therefore only
  the same option set with every value >= (a single job), or a simulation that finds no loss. Sentinel keeping
  everything (no retention, "do not prune") is never stricter.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import lru_cache
from typing import Any

from app.services.conductor.prefill import KEEP_KEYS

FULL_DEPTH = 7  # PBS's MAX_NAMESPACE_DEPTH: max-depth absent = every level below

NONE, ALL, KEEP = "none", "all", "keep"  # no job covers it / a covering job keeps everything / keep values


@dataclass(frozen=True)
class Today:
    """What the enabled prune jobs do to one namespace today."""

    kind: str  # NONE | ALL | KEEP
    keep: Mapping[str, int]  # the merged keep values (KEEP only; what a takeover adopts)
    jobs: tuple[str, ...]  # ids of the covering jobs
    # The keep values of each covering job (KEEP only): every one of them prunes, each on its own. The merged
    # `keep` is no rule any job applies; `stricter` compares against these.
    rules: tuple[Mapping[str, int], ...] = ()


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
    rules = tuple(keep_of(job) for job in covering)
    return Today(KEEP, {k: merged[k] for k in KEEP_KEYS if k in merged}, ids, rules)


def stricter(now: Today, sentinel: Mapping[str, int] | None) -> bool:
    """Whether Sentinel's retention (None or {} = it prunes nothing) could keep less than today's jobs: True when
    today nothing is pruned and Sentinel prunes, else `loses(today's jobs, sentinel)`. False means: the same
    option set as the one job with every value >=, or the simulation found no loss."""
    if not sentinel:
        return False
    if now.kind in (NONE, ALL):
        return True
    return loses(now.rules or (now.keep,), sentinel)


def dominates(mine: Mapping[str, int], theirs: Mapping[str, int]) -> bool:
    """The same keep options, each of `mine` >= `theirs`'. NOT a proof of a superset on any history (PBS's marks
    are not monotone); on a history `theirs` has pruned so far it keeps what `theirs` would keep (the case of a
    takeover or an emergency job taking over a group: tested on random histories)."""
    return bool(theirs) and set(mine) == set(theirs) and all(int(mine[k]) >= int(theirs[k]) for k in theirs)


def _valid(keep: Mapping[str, Any]) -> bool:
    return all(k in KEEP_KEYS and isinstance(v, int) and not isinstance(v, bool) and v >= 1 for k, v in keep.items())


# A fixed end for the synthetic histories of `loses` (pure: no clock). Every day (or week) of the HISTORY_YEARS
# before it is checked, so every phase of week, month and year is seen.
_LOSS_END = datetime(2030, 12, 31, 22, 0, tzinfo=UTC)
# Several backups a day (looked at only where keep-last or keep-hourly is in play): alternately 3 and 2 a day.
_MULTI_DAYS = 120
_MULTI_HOURS = ((1, 9, 17), (1, 13))
_SUB_DAILY = ("keep-last", "keep-hourly")


def _multi_history() -> list[datetime]:
    day = _LOSS_END.date()
    out = []
    for i in range(_MULTI_DAYS):
        d = day - timedelta(days=i)
        out += [datetime(d.year, d.month, d.day, h, 0, tzinfo=UTC) for h in _MULTI_HOURS[i % 2]]
    return sorted(out)


def _histories(*keeps: Mapping[str, int]) -> list[tuple[list[datetime], float]]:
    """The synthetic histories, oldest first, each with its snapshots per day: daily and weekly always, several a
    day where keep-last or keep-hourly is in play (one a day would never show what those keep)."""
    found: list[tuple[list[datetime], float]] = [
        (sorted(history(_LOSS_END, "daily")), 1.0),
        (sorted(history(_LOSS_END, "weekly")), 1 / 7),
    ]
    if any(k in keep for keep in keeps for k in _SUB_DAILY):
        found.append((_multi_history(), sum(len(h) for h in _MULTI_HOURS) / len(_MULTI_HOURS)))
    return found


def loses(rules: Iterable[Mapping[str, int]], mine: Mapping[str, int] | None) -> bool:
    """Whether `mine`, pruning a group that `rules` (each prunes on its own, in this order) have pruned until
    now, could remove a snapshot `rules` would keep: True unless `mine` keeps nothing less. No rule pruning
    today and `mine` prunes: True; `mine` empty (keeps everything): False. An invalid keep set: True (fail
    closed). One rule with the same option set and every value of `mine` >= (`dominates`): False. Otherwise a
    SIMULATION: on a regular history of one snapshot a day and one of one a week (HISTORY_YEARS long), and of
    several a day where keep-last or keep-hourly is in play, at EVERY point of it, what `rules` left so far,
    pruned by `mine`, must keep everything `rules` keep of it. An estimate on regular histories: a real history
    (missed days, other times of day) can differ."""
    if not mine:
        return False
    found = [dict(r) for r in rules if r]
    if not _valid(mine) or not all(_valid(r) for r in found):
        return True
    if not found:
        return True
    if len(found) == 1 and dominates(mine, found[0]):
        return False
    return _loss(tuple(_frozen(r) for r in found), _frozen(mine))


@lru_cache(maxsize=4096)
def _loss(rules: tuple, mine: tuple) -> bool:
    pruning = [dict(r) for r in rules]
    keep = dict(mine)
    for times, _per_day in _histories(keep, *pruning):
        left: set[datetime] = set()
        for t in times:
            left.add(t)
            for rule in pruning:
                left = kept(left, rule)
            theirs = left
            for rule in pruning:
                theirs = kept(theirs, rule)
            if not theirs <= kept(left, keep):
                return True
    return False


def gap_loses(rule: Mapping[str, int], job: Mapping[str, int] | None, gap_days: int) -> bool:
    """Whether a prune JOB `job` that fires ONCE on a group `rule` has pruned until some moment, after `gap_days`
    days in which nothing pruned (the emergency job: Sentinel is gone, the backups go on), could delete a
    snapshot `rule` would keep - kept by `rule` applied once to that state, or by `rule`'s own regular pruning over
    the gap. Identical keep values: never; `job` empty (keeps everything): never; an invalid keep set: True. Else a
    simulation on the synthetic histories (`_histories`), at every point, with the next snapshots of `gap_days`
    days (on the weekly history 1) added unpruned. An estimate like `loses`."""
    if not job:
        return False
    if not rule:
        return True
    if not _valid(job) or not _valid(rule):
        return True
    if _frozen(rule) == _frozen(job):
        return False
    return _gap_loss(_frozen(rule), _frozen(job), int(gap_days))


@lru_cache(maxsize=4096)
def _gap_loss(rule_t: tuple, job_t: tuple, gap_days: int) -> bool:
    rule, job = dict(rule_t), dict(job_t)
    for times, per_day in _histories(rule, job):
        gap = 1 if per_day < 1 else max(1, round(gap_days * per_day))
        left: set[datetime] = set()
        for i, t in enumerate(times):
            left.add(t)
            left = kept(left, rule)
            extra = times[i + 1 : i + 1 + gap]
            if len(extra) < gap:
                break
            state = left | set(extra)
            fire = kept(state, job)
            if not kept(state, rule) <= fire:
                return True
            regular = set(left)
            for e in extra:
                regular.add(e)
                regular = kept(regular, rule)
            if not regular <= fire:
                return True
    return False


def merge(found: Iterable[Today]) -> Today:
    """The most generous of several namespaces' retentions (a pull root and the sub-namespaces its offsite
    retention covers): any that prunes nothing (no job, or a job that keeps everything) makes the whole keep
    everything; else the largest value per keep option. That is what a root adopts - NOT a retention shown to
    keep what each source keeps (PBS's prune is not monotone): the caller checks it against EACH source with
    `stricter`. The result carries no `rules`."""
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
# own: a snapshot survives only if EVERY rule keeps it. Two rules cannot be ordered option by option: PBS
# counts a period only once over the options and a snapshot one option marks REMOVE is skipped by the later
# ones, so neither more options nor higher values guarantee a superset. Hence the simulation below.


def prune_text(value: Any) -> str | None:
    """THE normaliser of a PVE `prune-backups` value (pure): ONE canonical property string, None when not set.
    PVE answers a storage's value as a property string (`keep-daily=7,keep-last=3`) and a backup job's as a JSON
    OBJECT with string values (`{"keep-daily": "7"}`; seen live, PVE 9); both read the same here. Order: keep-all
    first, then keep-last, -hourly, -daily, -weekly, -monthly, -yearly; unknown keys at the end in their order.
    Used by the sync (storages), `pve_prune` (jobs) and `pve_write` (before and after a write)."""
    if value in (None, ""):
        return None
    if isinstance(value, Mapping):
        items = [(str(k), "1" if v is True else "0" if v is False else str(v)) for k, v in value.items()]
    else:
        items = [tuple(part.strip().partition("=")[::2]) for part in str(value).split(",") if part.strip()]
    if not items:
        return None
    order = ("keep-all", *KEEP_KEYS)
    known = sorted((kv for kv in items if kv[0] in order), key=lambda kv: order.index(kv[0]))
    rest = [kv for kv in items if kv[0] not in order]
    return ",".join(f"{k}={v}" for k, v in [*known, *rest])


def parse_pve(text: str | Mapping[str, Any] | None) -> dict[str, int] | None:
    """A PVE retention as keep values: the property string of a storage (`keep-daily=7,keep-last=3`,
    `keep-all=1`, `maxfiles=4`) or the JSON object a backup job comes back with (`{"keep-daily": "7"}`, values
    string or int; seen live, PVE 9). None = PVE does not prune (empty, keep-all=1, maxfiles=0) or the value
    cannot be read (then nothing is claimed)."""
    items: dict[str, str] = {}
    if isinstance(text, Mapping):
        items = {str(k): str(v).strip().lower() for k, v in text.items()}
    else:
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


_FORMATS = {
    "keep-hourly": "%Y/%m/%d/%H",
    "keep-daily": "%Y/%m/%d",
    "keep-weekly": "%G/%V",  # ISO week year / week
    "keep-monthly": "%Y/%m",
    "keep-yearly": "%Y",
}


@lru_cache(maxsize=200_000)
def _select_id(option: str, at: datetime, tz: tzinfo) -> str:
    if option == "keep-last":
        return at.isoformat()
    return at.astimezone(tz).strftime(_FORMATS[option])


def kept(
    times: Iterable[datetime], keep: Mapping[str, int], tz: tzinfo = UTC, *, protected: Iterable[datetime] = ()
) -> set[datetime]:
    """The snapshots a PBS prune with `keep` leaves of `times` (no keep option: all of them).

    A port of PBS's `compute_prune_info` / `mark_selections` (pbs-datastore src/prune.rs): the list newest first;
    keep-last, then keep-hourly, -daily, -weekly (ISO week, `%G/%V`), -monthly, -yearly, each in its own
    `mark_selections`: the periods of the snapshots already marked KEEP are `already_included`; going newest
    first, a snapshot that already has ANY mark (keep or remove) is skipped, a protected one is marked protected
    (always kept, takes no slot), one of an already included period is skipped; the first snapshot of a new
    period is KEEP - unless N periods are chosen already, then the option stops (`break`) - and every further one
    of a chosen period is REMOVE (later options skip it too). Unmarked ones are removed. Periods use `tz` (PBS:
    `strftime_local`). Incomplete snapshots and snapshots from the future are not modelled."""
    order = sorted(set(times), reverse=True)
    if not keep:
        return set(order)
    shielded = set(protected)
    mark: dict[datetime, str] = {}
    for option in KEEP_KEYS:
        count = int(keep.get(option, 0) or 0)
        if option not in keep:
            continue
        already = {_select_id(option, t, tz) for t, m in mark.items() if m == "keep"}
        chosen: set[str] = set()
        for t in order:
            if t in mark:
                continue
            if t in shielded:
                mark[t] = "protected"
                continue
            sel = _select_id(option, t, tz)
            if sel in already:
                continue
            if sel not in chosen:
                if len(chosen) >= count:
                    break
                chosen.add(sel)
                mark[t] = "keep"
            else:
                mark[t] = "remove"
    return {t for t in order if t in shielded or mark.get(t) == "keep"}


def replay(times: Iterable[datetime], rules: Iterable[Mapping[str, int]], tz: tzinfo = UTC) -> set[datetime]:
    """What really remains when every rule prunes the same group over time: the snapshots in chronological
    order; after each one PVE's rule (first in `rules`; it prunes right after the backup) and then the others
    (the PBS jobs and Sentinel prune once a day - with one snapshot a day or a week, pruning after each one is
    the same, a prune of an unchanged set changes nothing). Each rule prunes what the others left, so its
    keep-last/keep-daily reaches further back next time. Rules that keep everything do not prune."""
    pruning = [dict(r) for r in rules if r]
    left: set[datetime] = set()
    for t in sorted(set(times)):
        left.add(t)
        for keep in pruning:
            left = kept(left, keep, tz)
    return left


HISTORY_YEARS = 11  # long enough for every option in play (keep-yearly 10 needs ten years back)


def history(now: datetime, cadence: str, tz: tzinfo = UTC) -> list[datetime]:
    """A regular history up to `now`, newest first, HISTORY_YEARS long: one snapshot a day (daily guests) or a
    week (weekly guests) at `now`'s local time of day, stepping by LOCAL calendar days (no drift across DST)."""
    local = now.astimezone(tz)
    step = 7 if cadence == "weekly" else 1
    count = (HISTORY_YEARS * 366) // step + 1
    day = local.date()
    result = []
    for i in range(count):
        d = day - timedelta(days=i * step)
        at = datetime(d.year, d.month, d.day, local.hour, local.minute, tzinfo=tz)
        result.append(at.astimezone(UTC))
    return result


@dataclass(frozen=True)
class Kept:
    count: int
    oldest: datetime | None  # the oldest snapshot kept (None: nothing)
    everything: bool = False  # the rule keeps everything (does not prune)


@dataclass(frozen=True)
class Simulated:
    """`verdict`: "decisive" (what remains is exactly what PVE alone keeps, and less than the other rules keep),
    "laxer" (PVE has no effect: what remains is exactly what the other rules keep), "both" (several rules limit
    it). `pbs` None: no PBS job prunes there; `sentinel` None: Sentinel's retention is not in force there (it
    prunes only on an ACTIVE datastore); `sentinel_dry`: what it WOULD keep alone in a dry run."""

    pve: Kept
    pbs: Kept | None
    sentinel: Kept | None
    sentinel_dry: Kept | None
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
    *,
    sentinel_active: bool = True,
) -> Simulated:
    """Which rule decides in a namespace for one cadence: PVE's retention, the PBS prune jobs covering it (all of
    them run), and Sentinel's resolved retention (None: none; in force only when `sentinel_active`) - each alone
    and all together, by `replay`. Cached per (rules, cadence, hour of `now`, tz)."""
    hour = now.replace(minute=0, second=0, microsecond=0)
    return _simulate(
        _frozen(pve), tuple(_frozen(k) for k in pbs), None if sentinel is None else _frozen(sentinel),
        hour, cadence, tz, sentinel_active,
    )  # fmt: skip


def _frozen(keep: Mapping[str, int]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted((str(k), int(v)) for k, v in keep.items()))


@lru_cache(maxsize=512)
def _simulate(
    pve: tuple, pbs: tuple, sentinel: tuple | None, now: datetime, cadence: str, tz: tzinfo, active: bool
) -> Simulated:
    times = history(now, cadence, tz)
    pve_keep = dict(pve)
    pruning = [dict(k) for k in pbs if k]
    in_force = dict(sentinel) if (sentinel and active) else None
    others = [*pruning, *([in_force] if in_force else [])]
    pve_set = replay(times, [pve_keep], tz)
    pbs_set = replay(times, pruning, tz) if pruning else None
    others_set = replay(times, others, tz) if others else set(times)
    combined = replay(times, [pve_keep, *others], tz)
    if others and combined == others_set:
        verdict = "laxer"
    elif combined == pve_set and len(pve_set) < len(others_set):
        verdict = "decisive"
    else:
        verdict = "both"
    if sentinel is None:
        shown = dry = None
    elif not sentinel:
        shown, dry = (Kept(0, None, True), None) if active else (None, Kept(0, None, True))
    elif active:
        shown, dry = _summary(replay(times, [in_force], tz)), None
    else:
        shown, dry = None, _summary(replay(times, [dict(sentinel)], tz))
    return Simulated(
        _summary(pve_set), _summary(pbs_set) if pbs_set is not None else None, shown, dry,
        _summary(combined), verdict, bool(others),
    )  # fmt: skip


simulate.cache_clear = _simulate.cache_clear  # type: ignore[attr-defined]
