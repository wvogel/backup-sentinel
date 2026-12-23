"""How a datastore stands by the rules Backup Sentinel plans with, for the Run tab's lane of it. Pure.

Verify coverage: of the groups with a finished snapshot (in the namespaces asked about), how many need no
verify right now by the planner's own rule - no snapshot open (`planner._needs_verify`), or open ones whose
turn by the datastore's cadence has not come (`planner._verify_turn`; a group whose latest verify did not end
OK keeps its turn, `State.verify_cut`). A group whose newest judged snapshot
failed its verification is never covered; once a newer snapshot is verified the guest has a verified backup
again and the group counts by the rule above (the failed snapshot is open again when its retry is due). A group
whose turn came more than LATE_DAYS ago is late: only that is a warning, since right after the night's backups
an open group is the normal state.

Garbage collection: the planner starts one when its interval has passed and the datastore is idle, so one
that failed or was aborted comes again by itself. What it cannot heal is never finding a free moment: the
last successful GC older than GC_WARN (GC_CRITICAL) intervals is said. A GC running now is no warning."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any

from app.services.conductor import planner
from app.services.conductor.model import Datastore, Snap, State

LATE_DAYS = 2  # a group's verify is late this long after its turn came
GC_WARN = 2  # the last successful GC is older than this many intervals: a warning
GC_CRITICAL = 3

Place = tuple[str, str, str]  # pbs_host, store, namespace


def _open_since(s: Snap, d: Datastore) -> datetime:
    """Since when a snapshot is open: its end, the day its verification grew too old, or the day the retry
    of its failed verification came due."""
    if s.verify_failed_at is not None:
        return s.verify_failed_at + timedelta(days=planner.VERIFY_FAILED_RETRY_DAYS)
    if s.verified is not None:
        return s.verified + timedelta(days=d.verify_recheck_days + 1)
    return s.ended or s.time


def _failed_since(snaps: Collection[Snap]) -> datetime | None:
    """When the group's newest judged snapshot (verified or failed) failed its verification; None when that
    one is verified, or none is judged: a failure with a newer verified snapshot is over."""
    judged = [s for s in snaps if s.verified is not None or s.verify_failed_at is not None]
    return max(judged, key=lambda s: s.time).verify_failed_at if judged else None


def verify_cover(state: State, d: Datastore, places: Collection[Place] | None = None) -> dict[str, Any] | None:
    """{"all", "ok", "pct" (whole, truncated), "open": [{"ns", "group", "since", "status"}], "level"} of the
    datastore's groups in `places` (None: all of them); None when it has no group with a finished snapshot.
    status: open | late | failed; level: "" | warn (a late group) | critical (a failed one).

    "open" stands in the order the verifies are worked off: the group being verified now, then the planner's
    own order (`planner._verify_order`: the longest first by its last successful verify, then the oldest open
    snapshot, then the group). What may hold a group back at a given moment (a write into it, the night's
    backups, a pull's window) is not in it."""
    now = state.now
    count = ok = 0
    rest: list[dict[str, Any]] = []
    running = {(t.ds[0], t.ds[1], t.ns, t.group) for t in state.tasks if t.kind == "verify" and t.group}

    def turn(key: Any, pending: Collection[Snap], since: datetime) -> tuple[Any, ...]:
        est = state.verify_est_s.get(key) or planner.VERIFY_DEFAULT_S
        return (key not in running, -est, min((s.time for s in pending), default=since), key)

    for key, all_snaps in state.snaps.items():
        if (key[0], key[1]) != d.key or (places is not None and key[:3] not in places):
            continue
        snaps = planner.finished(all_snaps)
        if not snaps:
            continue
        count += 1
        failed = _failed_since(snaps)
        pending = [s for s in snaps if planner._needs_verify(s, d, now)]
        if failed is not None:
            rest.append(
                {"ns": key[2], "group": key[3], "since": failed, "status": "failed", "turn": turn(key, pending, failed)}
            )
        elif pending and planner._verify_turn(d, snaps, now, key in state.verify_cut):
            since = min(_open_since(s, d) for s in pending)
            last = max((s.verified for s in snaps if s.verified is not None), default=None)
            retry = any(planner._retry_due(s, now) for s in pending)  # then its turn came with the retry
            # its turn came with the cadence, not with the snapshot
            if key in state.verify_cut and last is not None:
                # a cut verify: the rest is open since that run verified its last snapshot - not since the
                # snapshots' own days (with a cadence they are rightly days old: that is not "late"), and not
                # since a turn still to come
                since = max(since, last)
            elif last is not None and d.verify_every_days and not retry:
                # the planner's turn comes VERIFY_EVERY_SLACK before the full days (seen live: "open since" a
                # time twelve hours ahead)
                since = max(since, last + timedelta(days=d.verify_every_days) - planner.VERIFY_EVERY_SLACK)
            since = min(since, now)
            late = now - since > timedelta(days=LATE_DAYS)
            status = "late" if late else "open"
            rest.append(
                {"ns": key[2], "group": key[3], "since": since, "status": status, "turn": turn(key, pending, since)}
            )
        else:
            ok += 1
    if not count:
        return None
    rest.sort(key=lambda r: r.pop("turn"))
    statuses = {r["status"] for r in rest}
    level = "critical" if "failed" in statuses else "warn" if "late" in statuses else ""
    return {"all": count, "ok": ok, "pct": ok * 100 // count, "open": rest, "level": level}


def gc_state(state: State, d: Datastore) -> dict[str, Any] | None:
    """{"last", "intervals" (whole, how many intervals ago), "interval_days", "retry" (a failed GC waits until
    then, or None), "level": warn | critical} when the datastore's last successful GC is overdue; else None
    (also while one runs, and where no successful GC is known at all: nothing to measure from)."""
    if d.last_gc_end is None or d.gc_interval_days <= 0:
        return None
    if any(t.kind == "gc" and t.ds == d.key for t in state.tasks):
        return None
    intervals = (state.now - d.last_gc_end) // timedelta(days=d.gc_interval_days)
    if intervals < GC_WARN:
        return None
    retry = state.not_before.get(("gc", (*d.key, "", "")))
    return {
        "last": d.last_gc_end,
        "intervals": int(intervals),
        "interval_days": d.gc_interval_days,
        "retry": retry if retry is not None and retry > state.now else None,
        "level": "critical" if intervals >= GC_CRITICAL else "warn",
    }


def gc_times(state: State, d: Datastore) -> dict[str, Any]:
    """When the datastore's garbage collection last ended and when the next one may start, for the diagram:
    {"last" (None: no successful one known), "running", "next", "due", "hold", "requested", "wait"}. `next` is the earliest start by
    the planner's rule (the interval after the last success, or the back-off after a failed one), only where
    Backup Sentinel starts the GC itself (mode active) and none runs; `due` says that moment has come (it starts
    once the datastore is idle); `hold` the end of the wait for an interrupted pull (`planner.pull_waits`);
    `requested` when an admin asked for a GC that is still open (`gc_request`) and `wait` why that one does not
    start with this plan (`planner.gc_hold`, "" = it starts; None without a request)."""
    out: dict[str, Any] = {
        "last": d.last_gc_end,
        "running": False,
        "next": None,
        "due": False,
        "hold": None,
        "requested": d.gc_requested_at,
        "wait": None,
    }
    if any(t.kind == "gc" and t.ds == d.key for t in state.tasks):
        out["running"] = True
        return out
    if d.mode != "active" or d.gc_interval_days <= 0:
        return out
    at = d.last_gc_end + timedelta(days=d.gc_interval_days) if d.last_gc_end is not None else state.now
    if d.gc_requested_at is not None:  # asked for: due at once (a back-off after a failed one still counts)
        at = state.now
        out["wait"] = planner.gc_hold(state, d.key)
    retry = state.not_before.get(("gc", (*d.key, "", "")))
    if retry is not None and retry > state.now:
        at = max(at, retry)
    if at > state.now:
        out["next"] = at
        return out
    out["due"] = True
    for wait in planner.pull_waits(state):
        if wait["reason"] == planner.GC_WAITS_FOR_PULL and wait["ds"] == d.key:
            out["hold"] = wait["until"]
    return out


def of_state(state: State, places: Collection[Place]) -> dict[tuple[str, str], dict[str, Any]]:
    """(pbs_host, store) -> {"verify": `verify_cover` of the cluster's places there, "gc": `gc_state`}."""
    stores = {p[:2] for p in places}
    return {
        d.key: {"verify": verify_cover(state, d, places), "gc": gc_state(state, d)}
        for d in state.datastores
        if d.key in stores and d.known
    }
