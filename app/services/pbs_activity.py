"""Garbage collections and verifications running on the PBS right now, on the
datastores that hold the cluster's backups (the ones in its diagram). What a
PBS does on a datastore the cluster has nothing on is none of its business:
such tasks are neither shown nor are their logs read.

Nothing asks a PBS on its own: only an open page's poll does (`refresh`), each
PBS at most every 30 s however many pages are open. Pages render from what
that left behind (`tasks`), never waiting for a PBS; with no page open, no
request is made at all.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

from app.services import topology_store
from app.services.pbs import (
    fetch_group_snapshots,
    fetch_measured_io,
    fetch_running_maintenance,
    fetch_running_sync_jobs,
    gc_sweep_seconds,
    last_run,
    maintenance_progress,
    pull_state,
)

logger = logging.getLogger(__name__)

# Ask a PBS at most this often.
_TTL = 30.0
# How old a state may be to still be shown when a page loads.
_SHOW_AGE = 120.0
# After a failed look (PBS down, rights missing): leave it alone this long.
_BACKOFF = 300.0
# A PBS verifying many single snapshots at once: read the logs of this many.
_MAX_TASKS = 12
# The last run's duration of a job hardly changes: ask once in this time.
_DURATION_TTL = 6 * 3600.0
_WORKERS = 8

_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
_next_look: dict[int, float] = {}
_durations: dict[tuple[int, str, str], tuple[float, dict[str, int | None]]] = {}
# The pulls running on a PBS at its last look: upid -> where the pull is (`pbs.pull_state`).
_pulls: dict[int, tuple[float, dict[str, dict[str, Any]]]] = {}
# Below this share of a phase its pace says too little to extrapolate from.
_ETA_MIN_PERCENT = 3.0
_lock = threading.Lock()


def clear() -> None:
    with _lock:
        _cache.clear()
        _next_look.clear()
        _durations.clear()
        _pulls.clear()


def tasks(pbs_id: int, max_age: float = _SHOW_AGE) -> list[dict[str, Any]]:
    """What the last look found running on this PBS; nothing once it is stale."""
    with _lock:
        hit = _cache.get(pbs_id)
    if hit is None or time.monotonic() - hit[0] >= max_age:
        return []
    return hit[1]


def _last_duration(conn: dict[str, Any], task: dict[str, Any]) -> dict[str, int | None]:
    """{"seconds", "sweep"} of the task's last finished run: how long it took and, for a garbage collection,
    how long its sweep (phase 2) took. Both None where there is no earlier run."""
    found: dict[str, int | None] = {"seconds": None, "sweep": None}
    # A single group or snapshot has no earlier run to compare with.
    if task["worker_type"] not in ("garbage_collection", "verificationjob", "verify"):
        return found
    key = (conn["id"], task["worker_type"], task["worker_id"])
    now = time.monotonic()
    with _lock:
        hit = _durations.get(key)
    if hit and now - hit[0] < _DURATION_TTL:
        return hit[1]
    try:
        last = last_run(conn, task["worker_type"], task["worker_id"]) or {}
        found["seconds"] = last.get("seconds")
        if task["kind"] == "gc" and last.get("upid"):
            found["sweep"] = gc_sweep_seconds(conn, last["upid"])
    except Exception as exc:
        logger.debug("Last run of %s on PBS %s unavailable: %s", task["worker_id"], conn.get("name"), exc)
    with _lock:
        _durations[key] = (now, found)
    return found


def gc_eta(task: dict[str, Any]) -> datetime | None:
    """When a running garbage collection would end, from its log. While sweeping (the last phase): the phase's
    pace so far, which is even. While marking: the pace so far - uneven, index files differ in size - plus
    the rest guessed: the time the last run's sweep took, else what the last run took beyond this marking,
    else nothing (the end of the marking is the earliest it can end). A long marking's log no longer shows
    where the phase began (only its end is read): it began with the task."""
    progress = task.get("progress") or {}
    at, percent = progress.get("at"), progress.get("percent")
    began = progress.get("phase_started") or (task.get("started") if progress.get("phase") == 1 else None)
    if began is None or at is None or percent is None or not _ETA_MIN_PERCENT <= percent <= 100 or at <= began:
        return None
    phase_end = began + (at - began) * (100 / percent)
    if progress.get("phase") != 1:
        return phase_end
    sweep = task.get("last_sweep_seconds")
    if sweep is None and task.get("last_seconds"):
        sweep = max(0.0, task["last_seconds"] - (phase_end - began).total_seconds())
    return phase_end + timedelta(seconds=sweep or 0)


def running_on(pbs_ids: list[int], store: str, kind: str) -> list[dict[str, Any]]:
    """The tasks of a kind the last looks found running on this datastore, through ANY registration of its PBS:
    one PBS is registered once per cluster, and each look keeps only the datastores of its cluster's diagram."""
    seen: dict[str, dict[str, Any]] = {}
    for pbs_id in pbs_ids:
        for task in tasks(pbs_id):
            if task["kind"] == kind and task["store"] == store:
                seen.setdefault(str(task.get("upid") or id(task)), task)
    return list(seen.values())


def pull(upid: str, max_age: float = _SHOW_AGE) -> dict[str, Any] | None:
    """Where the running pull with this UPID was at the last look of its PBS; None once that is stale."""
    now = time.monotonic()
    with _lock:
        for seen, pulls in _pulls.values():
            if upid in pulls and now - seen < max_age:
                return pulls[upid]
    return None


def _look_pulls(conn: dict[str, Any]) -> None:
    """The pulls running on this PBS (it is the target), each with the end of its log. A failure leaves the
    last state to age out: the garbage collections and verifications of this look are kept."""
    found: dict[str, dict[str, Any]] = {}
    try:
        for job in fetch_running_sync_jobs(conn)[:_MAX_TASKS]:
            try:
                state = pull_state(conn, job["upid"])
            except Exception as exc:
                logger.debug("Pull %s unreadable: %s", job["upid"], exc)
                continue
            if not state.get("finished"):
                found[job["upid"]] = state
    except Exception as exc:
        logger.debug("Running pulls of PBS %s unavailable: %s", conn.get("name"), exc)
        return
    with _lock:
        _pulls[conn["id"]] = (time.monotonic(), found)


def relevant_stores(conn: dict[str, Any]) -> set[str]:
    """This PBS's datastores in its cluster's diagram: the ones PVE backs up
    to and the ones holding synced copies of those backups."""
    topology = topology_store.load(conn["cluster_id"])
    return {
        store["store"]
        for column in topology["columns"]
        for group in column
        if group.get("conn_id") == conn["id"]
        for store in group["stores"]
    }


# The archive sizes of the snapshot a verify is at, read once per (task, snapshot): they do not change.
_verify_files: dict[tuple[str, str], dict[str, int]] = {}


def _verify_sizes(conn: dict[str, Any], task: dict[str, Any], progress: dict[str, Any]) -> dict[str, int]:
    """{archive: bytes} of the snapshot this verify reads right now, so the archives still ahead have a size
    (the log names one only once it is through). Empty where the task's place cannot be told."""
    snapshot = str(progress.get("snapshot") or "")
    key = (task["upid"], snapshot)
    if key in _verify_files:
        return _verify_files[key]
    parts = [p for p in str(task.get("target") or "").split("/") if p]
    at = next((i for i, p in enumerate(parts[:-1]) if p in ("vm", "ct", "host")), None)
    logged = snapshot.split("/")
    if len(logged) < 3:
        return {}
    group = "/".join(logged[-3:-1])
    before = parts[:at] if at is not None else parts
    marked = len(before) % 2 == 0 and all(before[i] == "ns" for i in range(0, len(before), 2))
    ns = "/".join(before[1::2] if marked else before) if before else "/".join(logged[:-3])
    sizes: dict[str, int] = {}
    for snap in fetch_group_snapshots(conn, task["store"], ns, group):
        if snap["backup_time"] == progress.get("snapshot_time"):
            sizes = dict(snap.get("archive_sizes") or {})
    with _lock:
        if len(_verify_files) > 200:
            _verify_files.clear()
        _verify_files[key] = sizes
    return sizes


# What the group's last verify read per archive, looked up once per running task.
_verify_known: dict[str, dict[str, int]] = {}


def _verify_data(conn: dict[str, Any], task: dict[str, Any]) -> dict[str, int]:
    """{archive: bytes of data} as the last own verify of this task's group read it (its first snapshot, read
    whole): what the volumes of the snapshot being read hold, as against their size. Stored with that task;
    where it was not (it ended before this was kept), its log is read once and the figures stored. Empty:
    not an own task, no verify before it, or its log is gone."""
    from app import db
    from app.services.conductor import task_log

    upid = task["upid"]
    if upid in _verify_known:
        return _verify_known[upid]
    data: dict[str, int] = {}
    before = db.verify_before(upid)
    if before is not None:
        if before["data"] is None:
            read = task_log.verify_data(conn, before["upid"])
            if read is not None:
                db.note_own_task_verify_data(before["id"], read)
            before["data"] = read
        data = {str(k): int(v) for k, v in (before["data"] or {}).items() if v}
    with _lock:
        if len(_verify_known) > 200:
            _verify_known.clear()
        _verify_known[upid] = data
    return data


def _look(conn: dict[str, Any]) -> None:
    try:
        found = fetch_running_maintenance(conn)
        if found:
            stores = relevant_stores(conn)
            found = [task for task in found if task["store"] in stores]
    except Exception as exc:
        logger.warning("Running tasks of PBS %s unavailable: %s", conn.get("name"), exc)
        with _lock:
            _next_look[conn["id"]] = time.monotonic() + _BACKOFF
        return
    result = []
    for task in found[:_MAX_TASKS]:
        try:
            progress = maintenance_progress(conn, task["upid"], task["kind"])
            if task["kind"] == "verify" and progress.get("snapshot"):
                try:
                    progress["sizes"] = _verify_sizes(conn, task, progress)
                except Exception as exc:  # the volumes ahead then stay without a size
                    logger.debug("Archive sizes of %s unavailable: %s", task["upid"], exc)
                try:
                    progress["data"] = _verify_data(conn, task)
                except Exception as exc:  # the volumes then show their size only
                    logger.debug("Data of the last verify for %s unavailable: %s", task["upid"], exc)
                try:  # what the PBS measures right now: the only figure while a volume is being read
                    progress["measured"] = fetch_measured_io(conn, task["store"])
                except Exception as exc:
                    logger.debug("Load graphs for %s unavailable: %s", task["upid"], exc)
        except Exception as exc:  # the task still shows as running, without figures
            logger.debug("Progress of %s unavailable: %s", task["upid"], exc)
            progress = {}
        if progress.get("finished"):
            continue
        last = _last_duration(conn, task)
        result.append(
            task | {"progress": progress, "last_seconds": last["seconds"], "last_sweep_seconds": last["sweep"]}
        )
    with _lock:
        _cache[conn["id"]] = (time.monotonic(), result)
    _look_pulls(conn)


def refresh(conns: list[dict[str, Any]]) -> None:
    """Look at the PBS that are due, side by side; the others keep their state."""
    now = time.monotonic()
    with _lock:
        due = [dict(c) for c in conns if now >= _next_look.get(c["id"], 0.0)]
        for conn in due:
            _next_look[conn["id"]] = now + _TTL
    if not due:
        return
    if len(due) == 1:
        _look(due[0])
        return
    with ThreadPoolExecutor(max_workers=min(_WORKERS, len(due))) as pool:
        list(pool.map(_look, due))
