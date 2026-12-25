"""The conductor's dry run: every minute, plan as if Backup Sentinel were in charge
and record what it would start — nothing is started or changed anywhere.

`record(obs, now)` (the second half of `engine.tick`): overlay the virtual
state on the observation → `plan()` → record the new decisions. Each
recorded start is a *virtual task* (`ours=True`, upid `virtual:<id>`) until
its estimated end; once ended, its effect (a snapshot,
a verification, a pull, a GC, a prune) is laid over what is observed until
real data supersedes it, so the next plan moves on instead of deciding the
same thing every minute. The real scheduled jobs keep running meanwhile: the
dry run shows what Backup Sentinel would start at each moment, given reality so far.

`timeline(...)` gives the cluster page what it needs to draw both side by side.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from app import db
from app.services import job_view, pbs_activity, topology_store
from app.services.conductor import estimates, observer
from app.services.conductor.model import Action, GroupKey, Snap, State, Task
from app.services.conductor.planner import expected_backup_s, plan, verify_waits
from app.services.conductor.settings import LINE_MBIT

logger = logging.getLogger(__name__)

# An end no history estimates (sync, verify, GC): one hour.
UNKNOWN_S = 3600
# Virtual effects older than this are ignored; rows older than KEEP_DAYS go.
EFFECT_DAYS = 8
KEEP_DAYS = 14

TASK_KIND = {
    "start_backup": "backup",
    "start_sync": "sync",
    "start_verify": "verify",
    "start_gc": "gc",
    "prune": "prune",
    "protect": "protect",
    "unprotect": "unprotect",
}
# Decided and done at once (no virtual duration): a prune, a protect, an unprotect.
INSTANT = ("prune", "protect", "unprotect")
_CLUSTER_KINDS = ("start_backup", "start_sync")  # gated by the cluster's switch; the rest by the datastore's
VIRTUAL_PREFIX = "virtual:"
MODE = "dry_run"  # conductor_decisions.mode of the dry run's rows; the rest is not virtual
ACTIVE = "active"  # the executor's rows (executor.MODE)
OWN_DAYS = 14  # how far back own tasks are read (the timeline shows 24 h; the box is offered for 14 days)

_lock = threading.Lock()  # one tick at a time, whoever calls it


def reset() -> None:
    """Nothing is cached between ticks (kept for symmetry with observer.reset)."""


# --- the virtual state (pure) ---


def _key(row: Mapping[str, Any]) -> GroupKey:
    return (row["pbs_host"], row["store"], row["ns"], row["grp"])


def overlay(
    state: State,
    rows: Iterable[Mapping[str, Any]],
    verify_failed: Mapping[GroupKey, Mapping[datetime, datetime]] | None = None,
) -> State:
    """The observed state with the dry run's virtual tasks on top: the ones
    still running occupy their node and slots; the ended ones (at most
    EFFECT_DAYS old, not aborted) leave their effect until real data
    supersedes it. A prune counts from its decision on; a protect / unprotect
    sets the copy's flag (and makes it Backup Sentinel's own protection, or no longer)."""
    now = state.now
    horizon = now - timedelta(days=EFFECT_DAYS)
    running: list[Task] = []
    snaps = {k: list(v) for k, v in state.snaps.items()}
    real_newest = {k: max((s.time for s in v), default=None) for k, v in state.snaps.items()}
    last_sync = dict(state.last_sync)
    last_prune = dict(state.last_prune)
    gc_end: dict[tuple[str, str], datetime] = {}
    verified: list[tuple[GroupKey, datetime, datetime]] = []
    flags: dict[tuple[GroupKey, datetime], Mapping[str, Any]] = {}
    for row in sorted(rows, key=lambda r: r["id"]):
        kind = TASK_KIND.get(row["kind"])
        if kind is None or row.get("mode", MODE) != MODE:  # an abort row: its effect is on the aborted row
            continue
        key = _key(row)
        if row["aborted_at"] is None and row["virtual_end"] > now and kind not in INSTANT:
            src = (row["src_host"], row["src_store"]) if row["src_host"] else None
            running.append(
                Task(
                    kind=kind,
                    ds=(row["pbs_host"], row["store"]),
                    ns=row["ns"],
                    group=row["grp"],
                    node=row["node"],
                    src=src,
                    started=row["virtual_start"],
                    ours=True,
                    cluster_id=row["cluster_id"],
                    upid=f"{VIRTUAL_PREFIX}{row['id']}",
                )
            )
            continue
        if row["aborted_at"] is not None or (row["virtual_end"] < horizon and kind not in ("protect", "unprotect")):
            continue  # (the latest virtual protect/unprotect of a snapshot counts however old)
        if kind == "backup":
            newest = real_newest.get(key)
            if newest is not None and newest >= row["virtual_start"]:
                continue  # a real backup since: reality supersedes the virtual one
            real = [s for s in state.snaps.get(key, ()) if s.time == newest]
            snaps.setdefault(key, []).append(
                Snap(row["virtual_start"], row["virtual_end"], None, bool(real and real[0].encrypted))
            )
        elif kind == "verify":
            verified.append((key, row["virtual_start"], row["virtual_end"]))
        elif kind == "sync":
            last_sync[key] = max(last_sync.get(key, row["virtual_end"]), row["virtual_end"])
        elif kind == "gc":
            ds = (row["pbs_host"], row["store"])
            gc_end[ds] = max(gc_end.get(ds, row["virtual_end"]), row["virtual_end"])
        elif kind == "prune":
            last_prune[key] = max(last_prune.get(key, row["decided_at"]), row["decided_at"])
        elif kind in ("protect", "unprotect") and row.get("snapshot_time") is not None:
            flags[(key, row["snapshot_time"])] = row  # the latest decision wins
    failed = verify_failed or {}
    own_protected = dict(state.own_protected)
    for (key, at), row in flags.items():
        if not any(s.time == at for s in snaps.get(key, ())):
            continue  # the copy is gone: nothing to lay over
        flag = row["kind"] == "protect"
        snaps[key] = [replace(s, protected=flag) if s.time == at else s for s in snaps[key]]
        if flag:  # the source it was set for (provenance, as a real one stores it)
            own_protected[(key, at)] = (row["src_host"], row["src_store"], row.get("src_ns") or "")
        else:
            own_protected.pop((key, at), None)

    def verifiable(key: GroupKey, s: Snap, started: datetime, ended: datetime) -> bool:
        """A virtual verify covers finished snapshots up to its start, unless a
        real verification failed after it ended (reality wins)."""
        failed_at = failed.get(key, {}).get(s.time)
        return (
            s.ended is not None
            and s.time <= started
            and (s.verified is None or s.verified < ended)
            and (failed_at is None or failed_at <= ended)
        )

    for key, started, ended in verified:  # after the virtual snapshots: they are verified too
        snaps[key] = [
            replace(s, verified=ended, verify_failed_at=None) if verifiable(key, s, started, ended) else s
            for s in snaps.get(key, ())
        ]
    datastores = tuple(
        replace(d, last_gc_end=max(gc_end[d.key], d.last_gc_end or gc_end[d.key])) if d.key in gc_end else d
        for d in state.datastores
    )
    return replace(
        state,
        tasks=state.tasks + tuple(running),
        snaps={k: tuple(sorted(v, key=lambda s: s.time)) for k, v in snaps.items() if v},
        last_sync=last_sync,
        last_prune=last_prune,
        datastores=datastores,
        own_protected=own_protected,
    )


def _in_dry_run(action: Action, state: State, route_modes: Mapping[int, str] | None = None) -> bool:
    """Whether the switch that gates the action is in dry run (an abort ends
    one of the dry run's own virtual tasks, so it always is)."""
    if action.kind == "abort":
        return action.upid.startswith(VIRTUAL_PREFIX)
    # --- stage 4: offsite --- a pull: its route's own switch (`route_modes`: the stored ones, before `record`
    # let routes left `off` follow their cluster); a route left off follows its cluster's dry run (stage 1)
    if action.kind == "start_sync" and action.route_id is not None:
        modes = route_modes if route_modes is not None else {r.id: r.mode for r in state.routes}
        mode = modes.get(action.route_id)
        if mode == "dry_run":
            return True
        if mode == "active":
            return False
    # --- end stage 4 ---
    if action.kind in _CLUSTER_KINDS:
        return any(c.id == action.cluster_id and c.mode == "dry_run" for c in state.clusters)
    return any(d.key == action.ds and d.mode == "dry_run" for d in state.datastores)


def verify_estimate(action: Action, state: State) -> tuple[int | None, int | None]:
    """(seconds, bytes) a verify the action starts is guessed to take by size (`estimates`): of the snapshots
    it names, else of the group's open ones. The bytes are known without a pace too: the first verify with a
    size is what the datastore's pace is learned from."""
    group = (*action.ds, action.ns, action.group)
    if action.snapshots:
        snaps = state.snaps.get(group, ())
        size = estimates.data_bytes([estimates.snapshot_bytes(snaps, at) for at in action.snapshots])
    else:
        size = state.verify_est_bytes.get(group)
    seconds = estimates.verify_seconds(size, estimates.verify_rate(state.verify_rate, action.ds))
    return seconds, size


def running_end(bar: dict[str, Any], state: State) -> datetime | None:
    """When a RUNNING verify or pull is guessed to end, from the state as it is now - whatever was guessed when
    it started (a flat hour before v4.19.0; the line's share changes as pulls end). A pull only goes on while
    its route's window is open: what is left of it (its whole time less what this run and the runs aborted at
    the window end before it have done) is counted in the route's open stretches, so an end past the window's
    close lands in a later window. Anything without an estimate keeps what it has (None)."""
    key = (bar["host"], bar["store"], bar["ns"], bar["group"])
    if bar["kind"] == "sync":
        return _pull_end(bar, key, state)
    if bar["kind"] == "verify":
        at = bar.get("snapshot_time")
        action = Action(kind="start_verify", ds=key[:2], ns=key[2], group=key[3],
                        snapshots=(at,) if at is not None else ())  # fmt: skip
        seconds = verify_estimate(action, state)[0]
    else:
        return None
    return bar["start"] + timedelta(seconds=seconds) if seconds else None


def _pulled_disks(own: Mapping[str, Any], host_of: Mapping[int, str]) -> dict[str, int] | None:
    """{archive: bytes} of the source snapshot a running own pull copies (None: not known)."""
    at = own.get("snapshot_time")
    if at is None or not own.get("src_host"):
        return None
    try:
        ids = [i for i, h in host_of.items() if h == own["src_host"]]
        return db.snapshot_archive_sizes(ids, own["src_store"], own.get("src_ns") or "", own["grp"],
                                         int(at.timestamp())) or None  # fmt: skip
    except Exception:
        logger.debug("Disks of a running pull unreadable", exc_info=True)
        return None


def _pulled_there(own: Mapping[str, Any], host_of: Mapping[int, str]) -> set[str]:
    """The index files the target already lists for the snapshot a running own pull copies (what an earlier run
    aborted at the window's end left there): the pull passes them without a log line."""
    at = own.get("snapshot_time")
    if at is None:
        return set()
    try:
        ids = [i for i, h in host_of.items() if h == own["pbs_host"]]
        return set(db.snapshot_archive_sizes(ids, own["store"], own["ns"] or "", own["grp"], int(at.timestamp())))
    except Exception:
        logger.debug("Archives of a running pull at its target unreadable", exc_info=True)
        return set()


PULL_EARLIER_DAYS = 14  # as long as the destination's GC waits for an interrupted pull (planner)


def earlier_fetched(rows: Iterable[Mapping[str, Any]], snapshot: int | None) -> dict[str, dict[str, Any]]:
    """Volume -> {"snapshot", "bytes", "rate", "done"}: what the own pulls before a running one fetched, from
    their logs (`pbs.pull_fetched`, oldest first) - for the PACE of a resumed pull only: what they fetched of
    another snapshot is fetched again (PBS skips only the complete volumes of the very snapshot it pulls;
    seen live 2026-12-08). A volume fetched whole counts with the newest snapshot it was fetched of; volumes
    fetched whole of the very snapshot pulled now are left out: their index is at the target
    (`_pulled_there`)."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        for entry in row.get("pull_fetched") or ():
            known = out.get(entry["archive"])
            if entry["done"] or known is None or not known["done"]:
                out[entry["archive"]] = dict(entry)
    return {
        name: e for name, e in out.items() if not (e["done"] and snapshot is not None and e["snapshot"] == snapshot)
    }


def _pulled_earlier(own: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """`earlier_fetched` for a running own pull ({}: nothing known)."""
    at = own.get("snapshot_time")
    try:
        rows = db.pulls_fetched_before(own["pbs_host"], own["store"], own["ns"] or "", own["grp"],
                                       own["started_at"] - timedelta(days=PULL_EARLIER_DAYS), own["id"])  # fmt: skip
        return earlier_fetched(rows, int(at.timestamp()) if at is not None else None)
    except Exception:
        logger.debug("Earlier pulls of a running pull unreadable", exc_info=True)
        return {}


PACE_MIN_S = 300  # the disks a pull is through with took at least this long: its own pace says something
MOVED_SHARE = 0.5  # of a disk's size fetched: the disk was really transferred, not found there already


def _left_by_disks(
    bar: Mapping[str, Any], seconds: float, resumed: bool, now: datetime, basis: dict[str, Any] | None = None
) -> tuple[float, bool] | None:
    """(seconds left, measured?) of a running pull by the disks its log says it is through with (the last look
    of an open page, `pbs_activity.pull`; nothing is asked of a PBS): each disk not through yet by its size at
    the pull's own pace - the time its finished disks took (what they fetched over their rate) per byte of
    their size; in a resumed pull only the disks really fetched count, the others pass in no time because
    their chunks are there. Before such a disk is through: at the estimate's pace. The disk pulled now counts
    less the time spent on it; once it has taken longer than that, it counts as its upper bound (all of it
    fetched at the rate measured) and the result is no longer "measured" (`basis["overrun"]`). `basis` takes the disks counted: how many of how many, and their bytes."""
    sizes = bar.get("archive_sizes") or {}
    total = sum(sizes.values())
    live = pbs_activity.pull(bar["upid"]) if bar.get("upid") else None
    if not live or total <= 0:
        return None
    done = {d["archive"]: d for d in live.get("done") or ()}
    took = size = fetched = 0.0
    for name, d in done.items():
        if not sizes.get(name) or d["rate"] <= 0 or (resumed and d["bytes"] < MOVED_SHARE * sizes[name]):
            continue
        took += d["bytes"] / d["rate"]
        size += sizes[name]
        fetched += d["bytes"]
    if resumed and took < PACE_MIN_S:  # no volume fetched whole in this run yet: the pace of the runs before
        for name, e in (bar.get("archives_earlier") or {}).items():
            if e["done"] and e["rate"] > 0 and sizes.get(name) and e["bytes"] >= MOVED_SHARE * sizes[name]:
                took += e["bytes"] / e["rate"]
                size += sizes[name]
    measured = took >= PACE_MIN_S
    pace = took / size if measured else seconds / total
    since = live.get("since")
    # disks the pull passes without a word: an earlier, aborted run copied them (the target lists their index)
    there = set(bar.get("archives_there") or ()) - {live.get("archive")}
    left = 0.0
    open_n = open_bytes = 0
    overrun = False
    for name, nominal in sizes.items():
        if name in done or name in there:
            continue
        open_n, open_bytes = open_n + 1, open_bytes + nominal
        need = nominal * pace
        if name == live.get("archive") and since is not None:
            spent = (now - since).total_seconds()
            if spent > need and measured and fetched > 0:
                # The pace is time per byte of a disk's SIZE: it holds only while each disk has the same share
                # of new data as the ones through. This disk has taken longer than that already (seen live
                # 2026-12-25: a 6 TiB data disk passed in under three hours because 84 GiB of it were new, so
                # the 150 GiB system disk after it was counted as four minutes - and ran on for half an hour
                # under "about 1 min left"). All that is known of it now is its upper bound: every byte of it
                # fetched at the rate the line gave so far.
                overrun = True
                need = nominal / (fetched / took)
            need = max(0.0, need - spent)
        left += need
    if basis is not None:
        basis |= {"disks": len(sizes), "disks_open": open_n, "bytes_open": open_bytes, "bytes": total,
                  "disks_there": len((there & set(sizes)) - set(done)), "overrun": overrun}  # fmt: skip
    return left, measured and not overrun


BESIDE_MIN_S = 300  # a pull beside this one that is over its own estimate (or has none) still takes this long


def _shared_line_s(bar: Mapping[str, Any], key: GroupKey, state: State, left: float) -> tuple[float, int]:
    """(seconds a running pull loses to the pulls beside it, how many those are): every other pull INTO its
    target or OUT OF its source shares the line with it (a line is symmetric: one the other way takes nothing,
    `estimates.line_share`) - but only for what is left of that pull (its estimate less its time so far and
    its aborted runs; `BESIDE_MIN_S` at least, one without an estimate an hour), never longer than this pull's
    own rest. With n beside it the pull gets 1/(n+1) of the line while they run."""
    rest = []
    for t in state.tasks:
        if t.kind != "sync" or not (t.ds[0] == key[0] or (t.src and t.src[0] == bar["src_host"])):
            continue
        other = (*t.ds, t.ns, t.group)
        if other == key or (t.upid and t.upid == bar.get("upid")):
            continue
        whole = state.sync_est_s.get(other) if t.group else None
        ran = (state.now - t.started).total_seconds() + state.pull_run_s.get(other, 0)
        rest.append(min(left, max(BESIDE_MIN_S, (whole or UNKNOWN_S) - ran)))
    if not rest:
        return 0.0, 0
    return sum(rest) / (len(rest) + 1), len(rest)


def _pull_end(bar: dict[str, Any], key: GroupKey, state: State) -> datetime | None:
    """A running pull's end, and in `bar["guess_basis"]` what it was counted from (shown in the bar's text: an
    end that moves must say which of its figures moved)."""
    if not bar.get("src_host"):
        return None
    basis: dict[str, Any] = {}
    if key in state.sync_est_basis:  # a first pull: by size, the line shared as it is now
        size = state.sync_est_basis[key][0]
        # The line as this pull has it alone. A pull beside it takes its share only while it runs
        # (`_shared_line_s`): its share of the line right now, laid over the whole rest, doubled the time left
        # for the minutes a small pull of another cluster ran at the same PBS (seen live 2026-12-07: the end
        # jumped by three days and back - and that one ran the other way, which costs nothing at all).
        bps = estimates.line_share((), state.line_mbit, key[0], bar["src_host"], LINE_MBIT)
        factor = state.pull_factor.get(key[:2])
        seconds = estimates.pull_seconds(size, bps, factor)
        basis |= {"source": "size", "size": size, "bps": bps, "factor": factor}
    else:  # pulled before: its last pull's time
        seconds = state.sync_est_s.get(key)
        basis["source"] = "last"
    if not seconds and bar.get("expected_end") is not None:
        # Nothing to estimate from in this tick's state: the time guessed when the pull started - but counted
        # like every other (less the aborted runs, only while the route's window is open). Shown as it was
        # stored, it ran straight across the closed hours (seen live 2026-12-07: "≈ 19:10" the next evening for
        # 20 hours of work in a window of 12.5).
        seconds = (bar["expected_end"] - bar["start"]).total_seconds()
        basis = {"source": "stored"}
    if not seconds:
        return None
    before = state.pull_run_s.get(key, 0)  # every run aborted at a window end since the last completed pull
    elapsed = (state.now - bar["start"]).total_seconds()
    left = seconds - elapsed - before
    basis |= {"seconds": seconds, "before": before, "elapsed": elapsed, "left_time": left}
    by_disks = _left_by_disks(bar, seconds, before > 0, state.now, basis)
    if by_disks is not None and by_disks[1]:  # the pull's own pace
        left = by_disks[0]
        bar["by_log"] = True
    elif by_disks is not None and basis.get("overrun"):
        # the disks' figure is an upper bound now: the time-based guess holds below it, the bound once that is over
        left = min(left, by_disks[0]) if left > 0 else by_disks[0]
    elif by_disks is not None:
        left = min(left, by_disks[0])
    if by_disks is not None:
        basis |= {"left_disks": by_disks[0], "measured": by_disks[1]}
    if basis["source"] == "size" and not bar.get("by_log") and left > 0:  # a measured pace has its neighbours in it
        shared, beside = _shared_line_s(bar, key, state, left)
        left += shared
        basis |= {"shared": shared, "beside": beside}
    basis["left"] = left
    bar["guess_basis"] = basis
    if left <= 0:  # over its estimate: said as such
        bar.pop("by_log", None)
        return bar["start"] + timedelta(seconds=max(1, seconds - before))
    route = next((r for r in state.routes if r.id == bar.get("route_id")), None)
    if route is not None:
        # The pull only runs while the route's window is open: the timeline draws its rest in those stretches.
        bar["open_spans"] = route.open_spans
    end = estimates.end_in_spans(state.now, left, route.open_spans if route is not None else ())
    basis["windowed"] = bool(route is not None and route.open_spans)
    basis["fits"] = end is not None
    return end


def _ds_health(places: set[tuple[str, str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    """`ds_health.of_state` over the last tick's state for the cluster's places; {} before the first tick (or
    when it cannot be worked out: the timeline is drawn without it)."""
    try:
        from app.services.conductor import ds_health, engine  # the engine imports this module

        state = engine.last_state()
        return ds_health.of_state(state, places) if state is not None else {}
    except Exception:
        logger.warning("Datastore health could not be worked out", exc_info=True)
        return {}


_guess_failed_logged = False


def _guess_running(real: list[dict[str, Any]]) -> None:
    """Every running verify and pull gets its expected end as of now (`running_end`); where that is not
    known, the end its decision row gave it stays."""
    waiting = [b for b in real if b["kind"] in ("verify", "sync") and b["end"] is None and b.get("group")]
    if not waiting:
        return
    try:
        from app.services.conductor import engine  # the engine imports this module

        state = engine.last_state()  # stays while a tick observes
    except Exception:
        state = None
    for bar in waiting:
        if state is None:  # before the first tick: a pull's stored guess knows no windows, so nothing is said
            if bar["kind"] == "sync":
                bar["expected_end"] = None
            continue
        try:
            end = running_end(bar, state)
        except Exception:  # a guess never takes the timeline down, nor the other bars' guesses
            end = None
            global _guess_failed_logged
            if not _guess_failed_logged:  # once per process, with the trace: it was invisible at debug level
                _guess_failed_logged = True
                logger.warning("A running %s could not be guessed (said once)", bar["kind"], exc_info=True)
        if end is not None:
            bar["expected_end"] = end
        elif bar["kind"] == "sync":
            # No end known for a pull: nothing is said. The guess stored at its start knows no windows - shown,
            # it promised an end across the hours the route is closed (seen live 2026-12-07, jumping in and out).
            bar["expected_end"] = None


BACKUP_PACE_DAYS = 60  # the finished backups a guest's pace is learned from


def _backup_pace(cluster_id: int, now: datetime) -> Any:
    """vmid -> bytes per second its backups ran at lately: the median of the guest's latest ones, else of the
    cluster's (None: none known). Read once, only when asked."""
    found: dict[str, Any] = {}

    def pace(vmid: int) -> float | None:
        if not found:
            rows = db.backup_paces(cluster_id, now - timedelta(days=BACKUP_PACE_DAYS))
            found["own"], found["all"] = {}, [float(r["throughput_bps"]) for r in rows]
            for r in rows:
                found["own"].setdefault(int(r["vmid"]), []).append(float(r["throughput_bps"]))
        own = found["own"].get(vmid, [])[-estimates.SAMPLES :]
        if own:
            return median(own)
        return median(found["all"]) if found["all"] else None

    return pace


def _measure_backups(real: list[dict[str, Any]], cluster_id: int, now: datetime) -> None:
    """A running backup of this cluster ends when its own log says (the progress last read of PVE), not when
    its earlier runs did - what is known now beats the guess made at its start. Its log gives a pace: the end
    extrapolated from it. Before that (the first percent of a large guest takes a while) the log already says
    how much there is to back up: that over the pace of the guest's earlier backups. Nothing is asked here."""
    # on its node's lane, or Backup Sentinel's own backup of this cluster on its datastore's lane (another cluster's
    # vm/103 on a shared datastore is not this cluster's)
    waiting = [b for b in real if b["kind"] == "backup" and b["end"] is None
               and (b["lane"].startswith("node:") or b.get("cluster_id") == cluster_id)]  # fmt: skip
    if not waiting:
        return
    try:
        from app.services import proxmox_progress

        progress = proxmox_progress.cached_progress(cluster_id)
        pace = _backup_pace(cluster_id, now)
        for bar in waiting:
            vmid = str(bar.get("group") or "").partition("/")[2]
            live = progress.get(int(vmid)) if vmid.isdigit() else None
            if not live:
                continue
            if live.get("eta") is not None:
                bar["expected_end"], bar["by_log"] = live["eta"], True
                continue
            size, started = live.get("target_bytes") or live.get("delta_bytes"), live.get("started_at")
            if size and started is not None and (bps := pace(int(vmid))):
                bar["expected_end"] = started + timedelta(seconds=int(size / bps))
    except Exception:  # a guess never takes the timeline down
        logger.debug("Running backups could not be measured", exc_info=True)


def expected_seconds(action: Action, state: State, obs: observer.Observation) -> int:
    """How long the task an action starts will take (a prune: no time): the virtual task's length here,
    the expected end of a real one in the executor's decision row (one estimate for both)."""
    group = (*action.ds, action.ns, action.group) if action.ds else None
    if action.kind == "start_backup":
        guest = next(
            (g for g in state.guests if g.cluster_id == action.cluster_id and g.target == group),
            None,
        )
        return expected_backup_s(guest) if guest else UNKNOWN_S
    if action.kind == "start_sync":
        return state.sync_est_s.get(group) or UNKNOWN_S
    if action.kind == "start_verify":
        return verify_estimate(action, state)[0] or obs.verify_est_s.get(group) or UNKNOWN_S
    if action.kind == "start_gc":
        return obs.gc_est_s.get(action.ds) or UNKNOWN_S
    return 0


def decision_row(action: Action, now: datetime, seconds: int, mode: str = MODE) -> dict[str, Any]:
    """One conductor_decisions row of an action (the dry run's, or with mode "active" the executor's)."""
    ds = action.ds or ("", "")
    src = action.src or ("", "")
    return {
        "decided_at": now,
        "cluster_id": action.cluster_id,
        "pbs_host": ds[0],
        "store": ds[1],
        "ns": action.ns,
        "grp": action.group,
        "node": action.node,
        "kind": action.kind,
        "reason": action.reason,
        "virtual_start": now,
        "virtual_end": now + timedelta(seconds=seconds),
        "mode": mode,
        "upid": action.upid,
        "route_id": action.route_id,
        "aborted_at": None,
        "ended": seconds == 0,
        "src_host": src[0],
        "src_store": src[1],
        # protect / unprotect: the one snapshot whose flag is set
        "snapshot_time": action.snapshots[0] if action.kind in ("protect", "unprotect") and action.snapshots else None,
        "src_ns": action.src_ns,
    }


def _same(row: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    fields = ("kind", "cluster_id", "pbs_host", "store", "ns", "grp", "node")
    return all(row[f] == new[f] for f in fields)


def tick(now: datetime) -> None:
    """One cycle of the conductor without an executor (`engine.tick`): kept
    for callers of the dry run alone."""
    from app.services.conductor import engine  # engine imports this module

    engine.tick(now, act=None)


def record(obs: observer.Observation, now: datetime) -> dict[GroupKey, str]:
    """The dry-run half of a cycle (see the module docstring): lay the dry
    run's virtual tasks over the observation, plan, record what a switch in
    dry run would start. A datastore in mode `active` gets no rows (its real
    tasks are Backup Sentinel's own). Returns the groups on datastores in dry run whose
    verify waits for a write of them (`planner.verify_waits`), for the Run tab."""
    with _lock:
        rows = db.list_conductor_decisions(now - timedelta(days=EFFECT_DAYS), mode=MODE)
        rows += [r for r in db.latest_protection_decisions(MODE) if r["id"] not in {x["id"] for x in rows}]
        # --- stage 4: offsite --- a route left `off` follows its cluster's dry run (stage 1), so it plans as dry run
        route_modes = {r.id: r.mode for r in obs.state.routes}
        observed = replace(
            obs.state, routes=tuple(replace(r, mode="dry_run") if r.mode == "off" else r for r in obs.state.routes)
        )
        # --- end stage 4 ---
        state = overlay(observed, rows, obs.verify_failed)
        running = [r for r in rows if r["aborted_at"] is None and r["virtual_end"] > now and r["kind"] in TASK_KIND]
        new: list[dict[str, Any]] = []
        for action in plan(state):
            if not _in_dry_run(action, state, route_modes):
                continue
            if action.kind == "abort":
                db.abort_conductor_decision(int(action.upid.removeprefix(VIRTUAL_PREFIX)), now)
                new.append(decision_row(action, now, 0))
                continue
            candidate = decision_row(action, now, expected_seconds(action, state, obs))
            if any(_same(r, candidate) for r in running):  # already running virtually (belt and braces)
                continue
            new.append(candidate)
        db.insert_conductor_decisions(new)  # ended marks and trimming: engine.tick, for every mode
        if new:
            logger.debug("Conductor dry run: %d decision(s) recorded", len(new))
        dry = {d.key for d in state.datastores if d.mode == "dry_run"}
        return {k: why for k, why in verify_waits(state).items() if k[:2] in dry}


# --- the timeline (data only; the cluster page draws it) ---


def topology_stores(topology: Mapping[str, Any], hosts: Mapping[int, str]) -> list[tuple[str, str]]:
    """(pbs_host, store) of every datastore a stored diagram shows, in diagram order."""
    stores: list[tuple[str, str]] = []
    for column in topology.get("columns", []):
        for group in column:
            host = hosts.get(group.get("conn_id"))
            for ds in group.get("stores", []) if host else ():
                if (host, ds["store"]) not in stores:
                    stores.append((host, ds["store"]))
    return stores


def _lanes(cluster_id: int, topology: Mapping[str, Any], hosts: Mapping[int, str]) -> tuple[list[dict[str, Any]], set]:
    lanes = [{"id": f"node:{n['name']}", "kind": "node", "label": n["name"]} for n in db.list_nodes(cluster_id)]
    stores = topology_stores(topology, hosts)
    lanes += [{"id": f"ds:{h}/{s}", "kind": "datastore", "label": f"{h}/{s}", "host": h, "store": s} for h, s in stores]
    return lanes, set(stores)


# A PBS backup writer starts this close to the PVE vzdump run of its guest (the observer's merge slack).
SAME_RUN = timedelta(minutes=2)


def guest_places(cluster_id: int, hosts: Mapping[int, str]) -> tuple[set[tuple[str, str, str]], set]:
    """(this cluster's places, the places of every other cluster): the namespaces (pbs_host, store, ns) the
    cluster's PVE storages write into and where its routes copy those (`observer._cluster_places`). A group
    on the PBS is a guest of a cluster only by this evidence, never by its bare vmid: two clusters sharing a
    datastore have their own vm/100 each."""
    routes = db.list_conductor_routes()
    here = observer._cluster_places(cluster_id, hosts, routes)
    other: set[tuple[str, str, str]] = set()
    for row in db.list_clusters():
        if row["id"] != cluster_id:
            other |= observer._cluster_places(row["id"], hosts, routes)
    return here, other


def _other_guests(cluster_id: int, hosts: Mapping[int, str]) -> Any:
    """A lookup (place, group, cluster id of an own task or None) -> (guest name, cluster name) or None for a
    group on a shared datastore that is ANOTHER cluster's guest: by an own task's cluster, else by its
    namespace when exactly one cluster writes (or copies) into it - never by the bare vmid. The other
    clusters' guests are read once, only when asked."""
    routes = db.list_conductor_routes()
    clusters = {row["id"]: row for row in db.list_clusters() if row["id"] != cluster_id}
    here = observer._cluster_places(cluster_id, hosts, routes)
    cache: dict[str, Any] = {}

    def owner_of(place: tuple[str, str, str]) -> int | None:
        if "places" not in cache:
            cache["places"] = {cid: observer._cluster_places(cid, hosts, routes) for cid in clusters}
        owners = [cid for cid, found in cache["places"].items() if place in found]
        return owners[0] if len(owners) == 1 and place not in here else None

    def names_of(cid: int) -> dict[str, str]:
        if cid not in cache:
            cache[cid] = {
                f"{'ct' if g['guest_type'] == 'lxc' else 'vm'}/{g['vmid']}": g["name"]
                for g in db.list_cluster_guests(cid)
            }
        return cache[cid]

    def lookup(place: tuple[str, str, str], group: str, own_cluster: int | None = None) -> tuple[str, str] | None:
        cid = own_cluster if own_cluster in clusters else owner_of(place)
        name = names_of(cid).get(group) if cid is not None and group else None
        return (name, str(clusters[cid].get("name") or clusters[cid].get("slug") or "")) if name else None

    return lookup


def owns_group(
    place: tuple[str, str, str],
    group: str,
    kind: str,
    started: datetime,
    places: tuple[set, set],
    runs: Iterable[tuple[str, datetime]],
) -> bool:
    """Whether a PBS task on `group` in `place` is this cluster's guest's (pure). Hard evidence only: the
    namespace is one only this cluster writes into (or copies into); in a namespace another cluster writes
    into as well, a backup is this cluster's when its own PVE backup run of the group (`runs`: (group,
    start)) began within SAME_RUN of the PBS writer. Anything else: not attributed (no guest name rather
    than a wrong one)."""
    here, other = places
    if not group or place not in here:
        return False
    if place not in other:
        return True
    return kind == "backup" and any(g == group and abs(at - started) <= SAME_RUN for g, at in runs)


# A backup's PBS task and the run the PVE sync stored of it start this close together.
WRITTEN_MATCH = timedelta(minutes=10)


def _backups_written(real: list[dict[str, Any]], runs: Iterable[Mapping[str, Any]]) -> None:
    """Give each ended backup of this cluster what it transferred, as its vzdump log counted it (`written`,
    bytes): the stored run of the same guest that started closest, within WRITTEN_MATCH. Left out where that
    run's log was not read (never a neighbouring run's size instead), for another cluster's guest and while it
    runs."""
    by_group: dict[str, list[tuple[datetime, int | None]]] = {}
    for run in runs:
        group = f"{'ct' if run['guest_type'] == 'lxc' else 'vm'}/{run['vmid']}"
        by_group.setdefault(group, []).append((run["started_at"], run.get("transferred_bytes")))
    for bar in real:
        if bar["kind"] != "backup" or bar.get("written") is not None or bar.get("end") is None:
            continue
        if bar.get("guest_cluster") or not bar.get("guest"):
            continue
        near = [(abs(at - bar["start"]), size) for at, size in by_group.get(bar["group"], ())]
        if near and (best := min(near, key=lambda hit: hit[0]))[0] <= WRITTEN_MATCH and best[1] is not None:
            bar["written"] = int(best[1])


def timeline(
    cluster_id: int,
    since: datetime,
    until: datetime,
    now: datetime | None = None,
    connections: list[dict[str, Any]] | None = None,
    topology: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What ran and what the dry run would have run between `since` and
    `until`, per lane (one per node of the cluster, one per datastore of its
    diagram). Bars: {"lane", "kind", "group", "guest", "start", "end", ...};
    real ones carry "ok" (None: still running, `end` None), virtual ones
    "reason", "aborted", "abort_reason" and "id". A backup has a bar in its
    node's lane and in its datastore's lane; "decisions" has one entry per
    decision (all its bars' lanes in "lanes", where it ran, why)."""
    now = now or datetime.now(UTC)
    connections = db.list_pbs_connections() if connections is None else connections
    topology = topology_store.load(cluster_id) if topology is None else topology
    host_of = {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}
    lanes, stores = _lanes(cluster_id, topology, host_of)
    lane_ids = {lane["id"] for lane in lanes}
    guests = db.list_cluster_guests(cluster_id)
    names = {f"{'ct' if g['guest_type'] == 'lxc' else 'vm'}/{g['vmid']}": g["name"] for g in guests}
    # The PVE node a guest's backup comes from (its node now: events store none) - a datastore's lane shows the
    # backups of each node on a line of their own.
    nodes = {f"{'ct' if g['guest_type'] == 'lxc' else 'vm'}/{g['vmid']}": g["node_name"] or "" for g in guests}

    def ds_lane(host: str, store: str) -> str | None:
        lane = f"ds:{host}/{store}"
        return lane if lane in lane_ids else None

    real: list[dict[str, Any]] = []
    places = guest_places(cluster_id, host_of)
    elsewhere = _other_guests(cluster_id, host_of)

    def anothers_task(kind: str, place: tuple[str, str, str], group: str) -> bool:
        """A datastore task (prune, verify, protect, a pull) on a group in a namespace only ANOTHER cluster
        writes or copies into: on a shared datastore that is the other cluster's business - drawn as an
        outline, not listed in this cluster's table. The table's rows are the real tasks, not only the
        decisions; seen live, most of them were the other cluster's pulls."""
        return bool(group) and kind not in ("backup", "gc") and place not in places[0] and place in places[1]

    def guest_name_of(place: tuple[str, str, str], group: str) -> str | None:
        if place in places[0] and place not in places[1]:
            return names.get(group)
        other = elsewhere(place, group)
        return other[0] if other else None

    # when an own task still running is expected to end: its decision row (decided at + the estimate the
    # executor wrote, `expected_seconds`), found by the task's UPID
    expected = {
        r["upid"]: r["virtual_end"]
        for r in db.list_conductor_decisions(since, mode="active")
        if r.get("upid") and r["kind"] in TASK_KIND
    }
    backup_runs = db.list_cluster_backup_runs(cluster_id, since, until)
    pve_runs = [(f"{'ct' if r['guest_type'] == 'lxc' else 'vm'}/{r['vmid']}", r["started_at"]) for r in backup_runs]
    for run in backup_runs:
        end = run["finished_at"] or (
            run["started_at"] + timedelta(seconds=run["duration_seconds"]) if run["duration_seconds"] else None
        )
        # A listed backup (status ok/failed) without a duration is OVER: its duration comes from the vzdump log,
        # which is read once the whole task has ended - for a PVE job backing up many guests (an emergency job,
        # a job not Backup Sentinel's) long after this guest was done. Never drawn as still running: its end is not
        # known yet, so it is a mark at its start.
        end_unknown = end is None and run["status"] in ("ok", "failed")
        if end_unknown:
            end = run["started_at"]
        if (end is not None and end < since) or f"node:{run['node']}" not in lane_ids:
            continue
        group = f"{'ct' if run['guest_type'] == 'lxc' else 'vm'}/{run['vmid']}"
        real.append(
            {
                "lane": f"node:{run['node']}",
                "kind": "backup",
                "group": group,
                "guest": run["name"],
                "start": run["started_at"],
                "end": end,
                "end_unknown": end_unknown,
                "ok": None if run["status"] not in ("ok", "failed") else run["status"] == "ok",
                "written": run.get("transferred_bytes"),
            }
        )
    pbs_ids = [i for i, h in host_of.items() if h in {s[0] for s in stores}]
    seen: set[tuple[str, str]] = set()
    # Backup Sentinel's own tasks: two bounded queries (this window's, filtered to the diagram's datastores in
    # SQL; whether there is any in OWN_DAYS). A task is drawn ONCE, as Backup Sentinel's: the PBS history row
    # of the same task (same UPID, or for a task without UPID the same group and start: the
    # observer's matcher) is dropped.
    own_tasks = db.list_own_tasks_for_stores(stores, since)
    own_recent = db.own_tasks_exist(stores, now - timedelta(days=OWN_DAYS))
    own_by_id = {t["id"]: t for t in own_tasks}
    history: list[dict[str, Any]] = []
    for task in db.list_pbs_tasks(pbs_ids, since - timedelta(days=2)):
        host = host_of[task["pbs_id"]]
        lane = ds_lane(host, task["store"])
        if lane is None or (host, task["upid"]) in seen:
            continue
        seen.add((host, task["upid"]))
        history.append({**task, "host": host, "lane": lane, "ns": task["ns"] or "", "group": task["group"] or ""})
    taken: set[int] = set()
    own_rows: list[dict[str, Any]] = []
    for kind in {t["kind"] for t in own_tasks}:
        mine = [t for t in own_tasks if t["kind"] == kind]
        of_kind = [(i, h) for i, h in enumerate(history) if h["kind"] == kind]
        found = observer.match_own(
            [h for _, h in of_kind],
            [
                {"host": t["pbs_host"], "store": t["store"], "ns": t["ns"], "group": t["grp"],
                 # stage 3: an own backup's UPID is PVE's; its PBS writer is matched by group and start
                 "upid": "" if t["kind"] == "backup" else t["upid"], "started": t["started_at"]}
                for t in mine
            ],
            ns_unnamed=kind == "backup",
        )  # fmt: skip
        for t, hit in zip(mine, found, strict=True):
            row = history[of_kind[hit][0]] if hit is not None else None
            if row is not None:
                taken.add(of_kind[hit][0])
            own_rows.append({**t, "seen": row})
    for i, task in enumerate(history):
        if i in taken or task["started"] >= until or (task["ended"] is not None and task["ended"] < since):
            continue
        # a guest of this cluster (a backup of it on an active cluster that is not Backup Sentinel's is the exception):
        # by its namespace or this cluster's PVE run, never by the bare vmid (another cluster's vm/100 on a shared
        # datastore is not this cluster's vm/100)
        mine = task["group"] in names and owns_group(
            (task["host"], task["store"], task["ns"]), task["group"], task["kind"], task["started"], places, pve_runs
        )
        # another cluster's guest on a datastore of this diagram: its name and its cluster
        other = None if mine else elsewhere((task["host"], task["store"], task["ns"]), task["group"])
        real.append(
            {
                "lane": task["lane"],
                "kind": task["kind"],
                "group": task["group"],
                "guest": names.get(task["group"]) if mine else (other[0] if other else None),
                "guest_cluster": other[1] if other else None,
                "anothers": anothers_task(task["kind"], (task["host"], task["store"], task["ns"]), task["group"]),
                "start": task["started"],
                "end": task["ended"],
                "ok": task["ok"],
                "cluster_guest": mine,
                "node": nodes.get(task["group"], "") if task["kind"] == "backup" and mine else "",
                "host": task["host"],
                "store": task["store"],
                "ns": task["ns"],
            }
        )
    for own in sorted(own_rows, key=lambda t: t["id"]):
        lane = ds_lane(own["pbs_host"], own["store"])
        # an own backup of ANOTHER cluster on a shared datastore: on the datastore's lane, without a guest name
        # (its vm/100 is not this cluster's) and never on this cluster's node of the same name
        other_cluster = own.get("cluster_id") is not None and own.get("cluster_id") != cluster_id
        if own["kind"] == "backup" and not other_cluster and f"node:{own.get('node')}" in lane_ids:
            # --- stage 3: Backup Sentinel's own backup on its node's lane; the run the PVE sync stored of it goes ---
            lane = f"node:{own['node']}"
            real = [r for r in real if not (r["lane"] == lane and r["kind"] == "backup" and not r.get("ours")
                    and r["group"] == own["grp"] and abs(r["start"] - own["started_at"]) <= timedelta(minutes=5))]  # fmt: skip
        ended, ok = own["ended_at"], own["ok"]
        seen_row = own["seen"]
        if ended is None and seen_row is not None and seen_row["ended"] is not None:
            ended, ok = seen_row["ended"], seen_row["ok"]  # PBS says it is over; the executor has not noticed yet
        if lane is None or own["started_at"] >= until or (ended or now) < since:
            continue
        # The guest's name only with the evidence a PBS task needs (`owns_group`): this cluster's own backup or
        # pull, else the namespace - another cluster's vm/100 on a shared datastore is not this cluster's vm/100.
        named = own["grp"] in names and not other_cluster
        if named and not (own["kind"] in ("backup", "sync") and own.get("cluster_id") == cluster_id):
            place = (own["pbs_host"], own["store"], own["ns"] or "")
            named = owns_group(place, own["grp"], own["kind"], own["started_at"], places, pve_runs)
        other = None
        if not named and own["grp"]:
            other = elsewhere((own["pbs_host"], own["store"], own["ns"] or ""), own["grp"], own.get("cluster_id"))
        real.append(
            {
                "lane": lane,
                "kind": own["kind"],
                "group": own["grp"],
                "guest": names.get(own["grp"]) if named else (other[0] if other else None),
                "guest_cluster": other[1] if other else None,
                "anothers": anothers_task(own["kind"], (own["pbs_host"], own["store"], own["ns"] or ""), own["grp"]),
                "start": own["started_at"],
                "end": ended,
                "ok": ok,
                "ours": True,
                "node": (own.get("node") or nodes.get(own["grp"], "")) if own["kind"] == "backup" and named else "",
                "expected_end": expected.get(own.get("upid")) if ended is None else None,
                "detail": own["detail"],
                "excerpt": own.get("log_excerpt"),
                "gc_removed": own.get("gc_removed_bytes"),  # what an ended GC freed (None: not read)
                "gc_pending": own.get("gc_pending_bytes"),
                "pull_bytes": own.get("pull_bytes"),  # what an ended pull fetched (None: not read)
                # what an ended verify read volume by volume (None: its log was not read; then at least the
                # data per volume where the settle kept it)
                "verify_result": own.get("verify_result"),
                "verify_data": own.get("verify_data"),
                # what an ended own backup transferred, read when it was settled (None: `_backups_written` asks
                # the run the PVE sync stored)
                "written": own.get("backup_bytes") if own["kind"] == "backup" else None,
                "task_id": own["id"],
                "upid": own.get("upid") or "",  # a running pull: what its log says now (`pbs_activity.pull`)
                "cluster_id": own.get("cluster_id"),  # an own backup's cluster (its count is the cluster's)
                "src_host": own.get("src_host") or "",  # an own pull's source (its count: `_own_counts`)
                "src_store": own.get("src_store") or "",
                "host": own["pbs_host"],
                "store": own["store"],
                "ns": own["ns"] or "",
                "snapshot_time": own.get("snapshot_time"),
                "route_id": own.get("route_id"),
                "archive_sizes": _pulled_disks(own, host_of) if ended is None and own["kind"] == "sync" else None,
                "archives_there": _pulled_there(own, host_of) if ended is None and own["kind"] == "sync" else None,
                "archives_earlier": _pulled_earlier(own) if ended is None and own["kind"] == "sync" else None,
            }
        )
    _guess_running(real)
    _measure_backups(real, cluster_id, now)
    _backups_written(real, backup_runs)

    virtual: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    rows = db.list_conductor_decisions(since, mode=MODE)

    def guest_name(row: Mapping[str, Any], kind: str) -> str | None:
        """The guest of a decision row, named like a real task's: this cluster's guest with the evidence
        `owns_group` asks for, else another cluster's guest on a datastore of this diagram."""
        grp = row["grp"]
        if not grp:
            return None
        place = (row["pbs_host"], row["store"], row["ns"] or "")
        at = row["virtual_start"]
        if grp in names and (row["cluster_id"] == cluster_id or owns_group(place, grp, kind, at, places, pve_runs)):
            return names[grp]
        other = elsewhere(place, grp)
        return other[0] if other else names.get(grp)  # nobody else's: this cluster's name for the id, as before

    def anothers(row: Mapping[str, Any]) -> bool:
        """A datastore's own decision (prune, verify, protect: no cluster on the row) about a group in a
        namespace only ANOTHER cluster writes or copies into: on a shared datastore that is the other cluster's
        business and not listed here (operator decision 2026-12-06). A row without a group (a GC) concerns
        every cluster of the datastore."""
        place = (row["pbs_host"], row["store"], row["ns"] or "")
        return bool(row["grp"]) and row["cluster_id"] is None and place not in places[0] and place in places[1]

    abort_reasons = {  # an abort row names the virtual task it ended in its upid
        int(r["upid"].removeprefix(VIRTUAL_PREFIX)): r["reason"]
        for r in rows
        if r["kind"] == "abort" and r["upid"].removeprefix(VIRTUAL_PREFIX).isdigit()
    }
    for row in rows:
        kind = TASK_KIND.get(row["kind"])
        if kind is None or row["virtual_start"] >= until:
            continue
        mine = row["cluster_id"] == cluster_id
        if not mine and (row["cluster_id"] is not None or (row["pbs_host"], row["store"]) not in stores):
            continue
        if anothers(row):
            continue
        bar = {
            "id": row["id"],
            "kind": kind,
            "group": row["grp"],
            "guest": guest_name(row, kind),
            "start": row["virtual_start"],
            "end": row["virtual_end"],
            "reason": row["reason"],
            "aborted": row["aborted_at"] is not None,
            "aborted_at": row["aborted_at"],
            "abort_reason": abort_reasons.get(row["id"], ""),
            "snapshot_time": row.get("snapshot_time"),
        }
        targets = [ds_lane(row["pbs_host"], row["store"])]
        if kind == "backup":
            targets.append(f"node:{row['node']}" if f"node:{row['node']}" in lane_ids else None)
        if kind == "sync" and row["src_host"]:
            targets.append(ds_lane(row["src_host"], row["src_store"]))
        lanes_of = [lane for lane in targets if lane]
        virtual += [{**bar, "lane": lane} for lane in lanes_of]
        # One entry per decision (a bar per lane above): the table and the tooltips read this.
        decisions.append(
            {
                **bar,
                "decided_at": row["decided_at"],
                "host": row["pbs_host"],
                "store": row["store"],
                "ns": row["ns"],
                "node": row["node"],
                "src_host": row["src_host"],
                "src_store": row["src_store"],
                "lanes": lanes_of,
            }
        )
    active_decisions: list[dict[str, Any]] = []
    active_rows = db.list_conductor_decisions(since, mode=ACTIVE)
    # A decision is listed by its ESTIMATED end, a task by its real times: a task that ended earlier than
    # estimated has left the window while its decision is still shown (seen live v4.8.3: "carried out - result
    # not recorded" for verifies that had ended OK 24 h before). Its result is read by id.
    missing = {row["task_id"] for row in active_rows if row.get("task_id")} - set(own_by_id)
    task_of = own_by_id | {t["id"]: t for t in db.list_own_tasks_by_ids(missing)}
    for row in active_rows:  # what the executor did or held back
        kind = TASK_KIND.get(row["kind"], "abort" if row["kind"] == "abort" else None)
        mine = row["cluster_id"] == cluster_id or (
            row["cluster_id"] is None and (row["pbs_host"], row["store"]) in stores
        )
        if kind is None or not mine or anothers(row):
            continue
        task = task_of.get(row.get("task_id"))
        active_decisions.append(
            {
                "id": row["id"],
                "kind": kind,
                "group": row["grp"],
                "guest": guest_name(row, kind),
                "start": row["virtual_start"],
                "end": row["virtual_end"],
                "reason": row["reason"],
                "aborted": False,
                "abort_reason": "",
                "decided_at": row["decided_at"],
                "host": row["pbs_host"],
                "store": row["store"],
                "ns": row["ns"],
                "node": row["node"],
                "src_host": row["src_host"],
                "src_store": row["src_store"],
                "snapshot_time": row.get("snapshot_time"),
                "task": {
                    "id": task["id"],
                    "end": task["ended_at"],
                    "ok": task["ok"],
                    "detail": task["detail"],
                    "excerpt": task.get("log_excerpt"),
                    "gc_removed": task.get("gc_removed_bytes"),
                    "gc_pending": task.get("gc_pending_bytes"),
                    "pull_bytes": task.get("pull_bytes"),
                }
                if task
                else None,
            }
        )
    return {
        "now": now,
        "since": since,
        "until": until,
        "lanes": lanes,
        "real": real,
        "virtual": virtual,
        "decisions": decisions,
        "active_decisions": active_decisions,
        # Backup Sentinel started something on a datastore of the diagram in the last OWN_DAYS days
        "own_recent": own_recent,
        # (pbs_host, store) -> its verify coverage and an overdue GC, by the last tick's state (`ds_health`)
        "ds_health": _ds_health(places[0]),
        # (place, group) -> the guest's name where the place says whose it is (never by the bare vmid), else None
        "guest_name": guest_name_of,
    }
