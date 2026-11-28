"""Find where scheduled jobs really collided in the past days.

Pure module: no database, no network. The caller passes plain lists of dicts.

``pbs_tasks`` (see ``app.db_conductor.list_pbs_tasks``) rely on the keys
``pbs_id``, ``upid``, ``kind`` (backup|sync|verify|gc|prune), ``store``,
``group`` ("vm/100", "ct/100" or ""), ``started`` and ``ended`` (None while
running; such a task ends at ``now``).

``backup_events`` rely on ``vmid`` (int or numeric str), ``node``, ``started``,
``finished`` (None -> ``now``) and the target storage as ``storage`` (str) or
``storages`` (list of str). A PBS task carries no PVE node, so it is joined to
the event of the same guest whose start is closest (within 10 minutes).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

MIN_WRITERS_OVERLAP = timedelta(minutes=5)
NODE_JOIN_WINDOW = timedelta(minutes=10)
RUN_GAP = timedelta(minutes=30)
WRITERS_LIMIT = 2
WRITERS_LIMIT_SLOW = 1
# A backup day runs noon to noon, so a night job that crosses midnight stays in one day.
DAY_SHIFT = timedelta(hours=12)


@dataclass(frozen=True)
class Collision:
    kind: str  # "gc_verify" | "prune_during_gc" | "writers" | "node_two_passes"
    pbs_id: int | None
    store: str
    node: str
    start: datetime
    end: datetime  # the overlap
    detail: dict[str, Any] = field(default_factory=dict)


def _end(task: dict[str, Any], now: datetime) -> datetime:
    return task.get("ended") or now


def _vmid(group: str) -> int | None:
    kind, _, rest = (group or "").partition("/")
    if kind in ("vm", "ct") and rest.isdigit():
        return int(rest)
    return None


def _event_storages(ev: dict[str, Any]) -> list[str]:
    stores = ev.get("storages")
    if stores:
        return [str(s) for s in stores]
    return [str(ev["storage"])] if ev.get("storage") else []


def _node_of(task: dict[str, Any], by_vmid: dict[int, list[dict[str, Any]]]) -> str | None:
    vmid = _vmid(task.get("group") or "")
    if vmid is None:
        return None
    best: tuple[timedelta, str] | None = None
    for ev in by_vmid.get(vmid, []):
        if not ev.get("started"):
            continue
        delta = abs(ev["started"] - task["started"])
        if delta <= NODE_JOIN_WINDOW and ev.get("node") and (best is None or delta < best[0]):
            best = (delta, str(ev["node"]))
    return best[1] if best else None


def _merged_tasks(
    pbs_tasks: list[dict[str, Any]], same_pbs: Callable[[int], Hashable]
) -> dict[tuple[Hashable, str], list[dict[str, Any]]]:
    groups: dict[tuple[Hashable, str], list[dict[str, Any]]] = defaultdict(list)
    seen: set[tuple[Hashable, str, str]] = set()
    for t in pbs_tasks:
        key = (same_pbs(t["pbs_id"]), t["store"])
        marker = (key[0], key[1], t["upid"])
        if marker in seen:
            continue
        seen.add(marker)
        groups[key].append(t)
    return groups


def _overlap(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> tuple[datetime, datetime] | None:
    start, end = max(a0, b0), min(a1, b1)
    return (start, end) if start < end else None


def _writer_intervals(spans: list[tuple[datetime, datetime, str]], limit: int) -> list[tuple[datetime, datetime, int]]:
    """Maximal intervals where more than `limit` distinct writers are active."""
    points = sorted(
        [(s, 1, w) for s, e, w in spans if s < e] + [(e, 0, w) for s, e, w in spans if s < e],
        key=lambda p: (p[0], p[1]),  # ends (0) before starts (1): touching is no overlap
    )
    active: dict[str, int] = defaultdict(int)
    out: list[tuple[datetime, datetime, int]] = []
    open_start: datetime | None = None
    peak = 0
    i = 0
    while i < len(points):
        when = points[i][0]
        # Apply every endpoint of one timestamp before judging: a handoff at `when` is no gap.
        while i < len(points) and points[i][0] == when:
            _, is_start, writer = points[i]
            i += 1
            if is_start:
                active[writer] += 1
            else:
                active[writer] -= 1
                if not active[writer]:
                    del active[writer]
        over = len(active) > limit
        if over and open_start is None:
            open_start, peak = when, len(active)
        elif over:
            peak = max(peak, len(active))
        elif open_start is not None:
            if when > open_start:
                out.append((open_start, when, peak))
            open_start = None
    return out


def _two_passes(backup_events: list[dict[str, Any]], now: datetime) -> list[Collision]:
    by_node_day: dict[tuple[str, Any], list[dict[str, Any]]] = defaultdict(list)
    for ev in backup_events:
        if ev.get("node") and ev.get("started"):
            by_node_day[(str(ev["node"]), (ev["started"] - DAY_SHIFT).date())].append(ev)
    out: list[Collision] = []
    for (node, _day), evs in sorted(by_node_day.items(), key=lambda kv: kv[0]):
        evs.sort(key=lambda e: e["started"])
        runs: list[dict[str, Any]] = []
        for ev in evs:
            end = ev.get("finished") or now
            if runs and ev["started"] <= runs[-1]["end"] + RUN_GAP:
                runs[-1]["end"] = max(runs[-1]["end"], end)
                runs[-1]["stores"].update(_event_storages(ev))
            else:
                runs.append({"start": ev["started"], "end": end, "stores": set(_event_storages(ev))})
        all_stores = set().union(*(r["stores"] for r in runs))
        if len(runs) >= 2 and len(all_stores) >= 2 and any(r["stores"] != runs[0]["stores"] for r in runs[1:]):
            out.append(
                Collision(
                    "node_two_passes",
                    None,
                    ", ".join(sorted(all_stores)),
                    node,
                    runs[0]["start"],
                    runs[-1]["end"],
                    {"runs": len(runs), "storages": sorted(all_stores)},
                )
            )
    return out


def find_collisions(
    pbs_tasks: list[dict[str, Any]],
    backup_events: list[dict[str, Any]],
    slow: Callable[[int, str], bool],
    now: datetime,
    same_pbs: Callable[[int], Hashable] = lambda pbs_id: pbs_id,
) -> list[Collision]:
    """All collisions, sorted by start. `same_pbs` maps a pbs_id to a canonical key so
    one physical store registered twice is merged (duplicate upids dropped) before counting;
    `Collision.pbs_id` is then the smallest pbs_id seen for that store, and `slow()` is called
    with that representative pbs_id. `node_two_passes` start/end span from the first to the
    last run of that node and backup day."""
    by_vmid: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for ev in backup_events:
        try:
            by_vmid[int(ev["vmid"])].append(ev)
        except (KeyError, TypeError, ValueError):
            continue

    out: list[Collision] = []
    for (_key, store), tasks in _merged_tasks(pbs_tasks, same_pbs).items():
        pbs_id = min(t["pbs_id"] for t in tasks)
        gcs = [t for t in tasks if t["kind"] == "gc"]
        for gc in gcs:
            g0, g1 = gc["started"], _end(gc, now)
            for t in tasks:
                if t["kind"] == "verify":
                    ov = _overlap(g0, g1, t["started"], _end(t, now))
                    if ov:
                        out.append(Collision("gc_verify", pbs_id, store, "", ov[0], ov[1]))
                elif t["kind"] == "prune" and g0 <= t["started"] < g1:
                    out.append(Collision("prune_during_gc", pbs_id, store, "", t["started"], min(_end(t, now), g1)))

        limit = WRITERS_LIMIT_SLOW if slow(pbs_id, store) else WRITERS_LIMIT
        spans = []
        for t in tasks:
            if t["kind"] == "backup":
                node = _node_of(t, by_vmid)
                spans.append((t["started"], _end(t, now), node if node else f"?{t['upid']}"))
        for start, end, peak in _writer_intervals(spans, limit):
            if end - start >= MIN_WRITERS_OVERLAP:
                out.append(Collision("writers", pbs_id, store, "", start, end, {"writers": peak, "limit": limit}))

    out.extend(_two_passes(backup_events, now))
    out.sort(key=lambda c: (c.start, c.kind, c.store))
    return out
