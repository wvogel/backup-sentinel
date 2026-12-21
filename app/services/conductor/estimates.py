"""How long a verify or a first pull will take, guessed from sizes (operator design 2026-12-06). Pure.

A verify: what it reads times the datastore's pace - of a group the newest open snapshot in full and a fixed
time for each further one (`open_bytes`, `LATER_SNAPSHOT_S`), of named snapshots `data_bytes` - the pace, learned from
Backup Sentinel's own finished verifies there (`verify_rates`: seconds per byte, the median of the latest ones). A
datastore without one of its own borrows the median of the others.

A first pull of a group: the newest source snapshot's size (a pull copies with `transfer-last=1`) over the
pull's share of the line (`line_share`: each PBS has one symmetric line; the pulls into a PBS share its
download, the pulls out of it its upload), times what earlier first pulls into the datastore really needed of that
(`pull_factors`: zeros, compression and chunks already there make a pull move less than the snapshot's size).
A group pulled before keeps the duration of its last pull (`offsite_observe`).

Every estimate remembers what it assumed (`conductor_tasks.est_bytes`, `est_bps`), so the next one learns from
how long the task really took. Sizes are the snapshots' sizes as PBS lists them."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from app.services.conductor.model import DsKey, GroupKey, Snap, Task

EXTRA_SHARE = 0.05  # of each further snapshot one task reads: a chunk is read once per task
# What each FURTHER snapshot of a group's verify takes. PBS reads a chunk once per task: the first snapshot it
# takes (the newest) is read whole, every later one only where it differs. Measured on 39 verifies of four
# clusters (2026-12-21, 303 later snapshots): about a minute each (median 54 to 72 s, some 8 GiB read) whether the
# first one took one minute or ten hours - a fixed time, not a share of anything's size (5 % of the first one's
# time was five times too little at the median, 25 % between a quarter and nine times the truth).
LATER_SNAPSHOT_S = 70.0
SAMPLES = 10  # the latest finished tasks a pace is learned from
MIN_SAMPLE_S = 60  # a shorter task says nothing about the pace (start-up, an empty snapshot)
FACTOR_RANGE = (0.02, 2.0)


def data_bytes(sizes: Sequence[int | None]) -> int | None:
    """What ONE task reads of these snapshots of one group: the largest in full and EXTRA_SHARE of each
    further one (None: no size known)."""
    known = sorted((int(s) for s in sizes if s), reverse=True)
    if not known:
        return None
    return int(known[0] + EXTRA_SHARE * sum(known[1:]))


def open_bytes(snaps: Iterable[Snap], rate: float | None = None) -> int | None:
    """What a verify of the group costs now, in bytes at the datastore's pace (`rate`, seconds per byte): of
    its finished snapshots not verified on this datastore the newest in full (PBS takes it first and reads it
    whole), and LATER_SNAPSHOT_S for each further one - as bytes, so that seconds = bytes x pace holds for the
    estimate and for the pace learned from it. Without a pace only the newest one's size (None: no size
    known)."""
    open_ = sorted((s for s in snaps if s.ended is not None and s.verified is None), key=lambda s: s.time)
    sizes = [int(s.size) for s in open_ if s.size]
    if not sizes:
        return None
    first = int(open_[-1].size or 0) or max(sizes)
    later = len(open_) - 1
    return first + (int(later * LATER_SNAPSHOT_S / rate) if rate and later else 0)


def snapshot_bytes(snaps: Iterable[Snap], at: datetime) -> int | None:
    return next((s.size for s in snaps if s.time == at and s.size), None)


def _key(row: Mapping[str, Any]) -> GroupKey:
    return (row["pbs_host"], row["store"], row["ns"] or "", row["grp"] or "")


def _seconds(row: Mapping[str, Any]) -> float:
    return (row["ended_at"] - row["started_at"]).total_seconds()


def verify_rates(own_rows: Iterable[Mapping[str, Any]], snaps: Mapping[GroupKey, Sequence[Snap]]) -> dict[DsKey, float]:
    """Datastore -> seconds per byte, from Backup Sentinel's finished verifies there. What a verify read: what its
    estimate assumed (`est_bytes`), else - a verify of one snapshot started before that was stored - the
    snapshot's size while it is still listed."""
    found: dict[DsKey, list[tuple[datetime, float]]] = {}
    for row in own_rows:
        if row["kind"] != "verify" or not row.get("ok") or row.get("ended_at") is None or not row.get("grp"):
            continue
        seconds = _seconds(row)
        size = row.get("est_bytes")
        if not size and row.get("snapshot_time") is not None:
            size = snapshot_bytes(snaps.get(_key(row), ()), row["snapshot_time"])
        if size and seconds >= MIN_SAMPLE_S:
            found.setdefault((row["pbs_host"], row["store"]), []).append((row["ended_at"], seconds / size))
    return {ds: median(rate for _at, rate in sorted(rows)[-SAMPLES:]) for ds, rows in found.items()}


def verify_rate(rates: Mapping[DsKey, float], ds: DsKey) -> float | None:
    """The datastore's pace, else the median of the others (None: no verify measured anywhere)."""
    if ds in rates:
        return rates[ds]
    return median(rates.values()) if rates else None


def verify_seconds(size: int | None, rate: float | None) -> int | None:
    return max(1, int(size * rate)) if size and rate else None


def pull_factors(own_rows: Iterable[Mapping[str, Any]]) -> dict[DsKey, float]:
    """Target datastore -> how much of "size over the share of the line" a first pull really took there."""
    found: dict[DsKey, list[tuple[datetime, float]]] = {}
    for row in own_rows:
        if row["kind"] != "sync" or not row.get("ok") or row.get("ended_at") is None:
            continue
        size, bps = row.get("est_bytes"), row.get("est_bps")
        seconds = _seconds(row)
        if size and bps and seconds >= MIN_SAMPLE_S:
            factor = seconds * bps / (size * 8)
            found.setdefault((row["pbs_host"], row["store"]), []).append((row["ended_at"], factor))
    low, high = FACTOR_RANGE
    return {ds: min(high, max(low, median(f for _at, f in sorted(rows)[-SAMPLES:]))) for ds, rows in found.items()}


def line_share(
    tasks: Iterable[Task],
    lines: Mapping[str, int],
    dst: str,
    src: str,
    default: int,
    into: int = 0,
    out_of: int = 0,
) -> int:
    """The bit/s a NEW pull from `src` into `dst` gets. A line is symmetric, so each direction is shared on
    its own: `dst`'s download by the pulls INTO it, `src`'s upload by the pulls OUT OF it, and this one; the
    smaller of both. A pull the other way (out of `dst`, into `src`) takes nothing from it (operator
    2026-12-08: a pull out of the target moved the pull into it by less than 1 %). `into` / `out_of`: pulls
    started beside it in that direction that `tasks` does not show yet."""
    tasks = [t for t in tasks if t.kind == "sync"]
    down = sum(1 for t in tasks if t.ds[0] == dst) + into
    up = sum(1 for t in tasks if t.src and t.src[0] == src) + out_of
    return int(
        min(
            int(lines.get(dst) or default) * 1_000_000 / max(1, down + 1),
            int(lines.get(src) or default) * 1_000_000 / max(1, up + 1),
        )
    )


def pull_seconds(size: int | None, bps: int, factor: float | None) -> int | None:
    if not size or bps <= 0:
        return None
    return max(1, int(size * 8 / bps * (factor if factor is not None else 1.0)))


def end_in_spans(now: datetime, remaining_s: float, spans: Sequence[tuple[datetime, datetime]]) -> datetime | None:
    """When `remaining_s` of work that only goes on inside `spans` (open stretches from `now` on) is done;
    None when they do not hold that much. Without spans: straight on from `now`."""
    if not spans:
        return now + timedelta(seconds=remaining_s)
    for start, end in spans:
        start = max(start, now)
        room = (end - start).total_seconds()
        if room <= 0:
            continue
        if remaining_s <= room:
            return start + timedelta(seconds=remaining_s)
        remaining_s -= room
    return None
