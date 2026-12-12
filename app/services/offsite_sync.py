"""Which guests are being synced offsite right now, and how far each of their volumes is.

Read-only. The pulling PBS's running sync jobs (one task list per PBS) and the log of each job
(parsed by `sync_log`) say which groups are being copied and which of their archives are done; the
job's stored config says from which host, datastore and namespace. A guest of a cluster is matched
by the place its backups land in and its group.

A PBS is never asked while a page or a poll waits: the reads run in a background thread, one at a
time per PBS, started by a request when the last try is older than `_TTL` seconds. A request answers
at once with what the last good read found, and a result older than `_STALE` seconds is no result
(a PBS that stopped answering must not keep a sync "running" for ever). When unsure: nothing.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app import db
from app.services import job_view, pbs, pbs_topology
from app.services.conductor import page as conductor_page
from app.services.conductor import proposal_store
from app.services.sync_log import SyncNow, parse_all

logger = logging.getLogger(__name__)

Place = tuple[str, str, str]  # (PBS host, datastore, namespace)

_TTL = 20.0  # a PBS is asked at most this often
_STALE = 150.0  # a read older than this is no longer shown
_PEEK_AGE = 45.0  # how old a result may be to be drawn when a page loads
_WINDOW = 300  # log lines per read
_MAX_READS = 3  # reads to find the start of every group in flight

_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="offsite-sync")


def _now() -> float:
    return time.monotonic()


def _run(fn: Any, *args: Any) -> None:
    """Runs a read in the background (tests replace this to run it at once)."""
    _executor.submit(fn, *args)


@dataclass(frozen=True)
class _Task:
    """A running sync job as the last good read saw it."""

    upid: str
    job_id: str
    started: datetime | None
    groups: tuple[SyncNow, ...]  # in flight; empty between groups or when its log was unreadable


@dataclass
class _Entry:
    """What is known of one PBS: the last GOOD read and, separately, when the next try is due."""

    tasks: list[_Task] = field(default_factory=list)
    good_at: float | None = None  # when `tasks` was read; never moved by a failed try
    tried_at: float = -1e9
    busy: bool = False
    failing: bool = False


_entries: dict[int, _Entry] = {}
_warned: set[tuple[int, str]] = set()  # (pbs id, upid) whose log failed (warned once)
_cluster_cache: dict[
    int, tuple[float, dict[int, dict[str, Any]]]
] = {}  # cluster id -> (oldest good read behind it, result)


def clear() -> None:
    with _lock:
        _entries.clear()
        _warned.clear()
        _cluster_cache.clear()


# ── Pure: sources, places, matching, volumes ────────────────────────────────────────────


def job_source(job: Mapping[str, Any], hosts: Mapping[int, str]) -> Place | None:
    """(host, datastore, namespace) a pull job copies from, from its stored config. A job
    without a remote reads a datastore of its own PBS."""
    if job.get("remote_name"):
        host = hosts.get(job.get("remote_pbs_id")) or job_view.pbs_host("//" + str(job.get("remote_host") or ""))
    else:
        host = hosts.get(job["pbs_id"], "")
    store = str(job.get("remote_store") or "")
    return (host, store, str(job.get("remote_ns") or "")) if host and store else None


def _under(ns: str, parent: str) -> bool:
    return not parent or ns == parent or ns.startswith(parent + "/")


def guest_group(guest: Mapping[str, Any]) -> str:
    return f"{'ct' if guest.get('guest_type') == 'lxc' else 'vm'}/{guest['vmid']}"


def guest_places(storages: Iterable[str], targets: Iterable[Mapping[str, Any]], hosts: Mapping[int, str]) -> set[Place]:
    """Where backups to these PVE storages land: (host, datastore, namespace) of each PBS storage."""
    wanted = set(storages)
    return {
        (proposal_store.target_host(t, hosts), t["datastore"], t.get("namespace") or "")
        for t in targets
        if t["storage_id"] in wanted
    }


def is_match(source: Place, now: SyncNow, group: str, places: set[Place]) -> bool:
    """Whether the group `now` is copying is this guest's: same host and datastore, same group, and the
    namespace the log names for it. Without a header for it only the job's own source namespace counts
    (a sibling namespace with the same group number must not be marked)."""
    if now.group != group:
        return False
    wanted = source[2] if now.source_ns is None else now.source_ns
    return any((host, store) == source[:2] and ns == wanted for host, store, ns in places)


_DRIVE_RE = re.compile(r"^drive-([a-z]+\d+)(?:-backup)?\.img\.fidx$")
_ROOT_ARCHIVES = ("root.pxar.didx", "root.mpxar.didx", "root.ppxar.didx")


def dev_of(archive: str) -> str | None:
    """The guest config key an archive belongs to: drive-scsi4.img.fidx -> scsi4,
    drive-tpmstate0-backup.img.fidx -> tpmstate0."""
    match = _DRIVE_RE.match(archive)
    return match.group(1) if match else None


def _done_at(now: SyncNow, names: tuple[str, ...]) -> datetime | None:
    times = [now.archive_times[n] for n in names if n in now.archive_times]
    return max(times) if times else None


def volume_rows(
    guest_type: str,
    disks: list[dict[str, Any]],
    now: SyncNow,
    claim_pending: bool = True,
    there: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """One row per volume of the guest's snapshot: {"key", "state" (done/running/pending), "size",
    "rate", "extra"}. Disks left out of backups are not expected; an archive that belongs to no
    listed disk is an extra row named by its file. When the log read starts after the group's
    start (`now.complete` False) or the guest is ambiguous, only what the log says is claimed."""
    claim = claim_pending and now.complete
    done, running = now.archives_done, now.archive_running
    rows: list[dict[str, Any]] = []
    known: set[str] = set()
    if guest_type == "lxc":
        known = set(_ROOT_ARCHIVES)
        parts = [a for a in _ROOT_ARCHIVES if a in done]
        split_done = "root.mpxar.didx" in done and "root.ppxar.didx" in done
        if "root.pxar.didx" in done or split_done:
            size, rate = done.get("root.pxar.didx") or done["root.ppxar.didx"]
            rows.append(
                {
                    "key": "root",
                    "state": "done",
                    "size": size,
                    "rate": rate,
                    "extra": False,
                    "at": _done_at(now, ("root.pxar.didx", "root.ppxar.didx")),
                    "start": now.archive_started.get("root.pxar.didx") or now.archive_started.get("root.mpxar.didx"),
                }
            )
        elif running in _ROOT_ARCHIVES or parts:
            rows.append(
                {
                    "key": "root",
                    "state": "running",
                    "size": "",
                    "rate": "",
                    "extra": False,
                    "start": now.archive_started.get(running or ""),
                }
            )
        elif claim:
            rows.append({"key": "root", "state": "pending", "size": "", "rate": "", "extra": False})
    else:
        by_dev = {dev_of(name): (name, value) for name, value in done.items() if dev_of(name)}
        # A pull going on with a snapshot an earlier run left unfinished (aborted at the window's end) passes the
        # disks that are there already without a log line: `there` names the index files the target lists for
        # that snapshot. Seen live 2026-12-07: three of six disks were copied, all but the running one "pending".
        there = {dev_of(name) for name in there if dev_of(name)} - set(by_dev)
        there.discard(dev_of(running) if running else None)
        # In the order PBS pulls them: by the archive's file name, descending (tpmstate0, scsi3 ... scsi0,
        # efidisk0 - read from pull logs, 2026-12-11), so the row fills from left to right.
        for disk in sorted(disks, key=lambda d: f"drive-{d['dev']}.img.fidx", reverse=True):
            if disk.get("in_backup") is False:
                continue
            dev = disk["dev"]
            if dev in by_dev:
                size, rate = by_dev[dev][1]
                rows.append(
                    {
                        "key": dev,
                        "state": "done",
                        "size": size,
                        "rate": rate,
                        "extra": False,
                        "at": now.archive_times.get(by_dev[dev][0]),
                        "start": now.archive_started.get(by_dev[dev][0]),
                    }
                )
                known.add(by_dev[dev][0])
            elif running and dev_of(running) == dev:
                rows.append(
                    {
                        "key": dev,
                        "state": "running",
                        "size": "",
                        "rate": "",
                        "extra": False,
                        "start": now.archive_started.get(running),
                    }
                )
                known.add(running)
            elif dev in there:
                rows.append({"key": dev, "state": "done", "size": "", "rate": "", "extra": False, "there": True})
            elif claim:
                rows.append({"key": dev, "state": "pending", "size": "", "rate": "", "extra": False})
    for name, (size, rate) in done.items():
        if name not in known:
            rows.append(
                {
                    "key": name,
                    "state": "done",
                    "size": size,
                    "rate": rate,
                    "extra": True,
                    "at": now.archive_times.get(name),
                    "start": now.archive_started.get(name),
                }
            )
    if running and running not in known:
        rows.append(
            {
                "key": running,
                "state": "running",
                "size": "",
                "rate": "",
                "extra": True,
                "start": now.archive_started.get(running),
            }
        )
    return rows


# ── Reading the PBS (background) ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Running:
    """A pull sync job that is running now."""

    pbs_id: int
    pbs_host: str
    job: Mapping[str, Any]
    upid: str
    started: datetime | None
    source: Place | None
    groups: tuple[SyncNow, ...]


def _read_groups(conn: dict[str, Any], upid: str) -> tuple[SyncNow, ...]:
    """The groups in flight in a task's log: its end, and further back until every group's start is read."""
    lines: list[str] = []
    before: int | None = None
    groups: list[SyncNow] = []
    for _ in range(_MAX_READS):
        texts, start, _finished = pbs.task_log_window(conn, upid, before=before, lines=_WINDOW)
        lines = texts + lines
        groups = parse_all(lines)
        if start == 0 or not any(not g.complete for g in groups):
            break
        before = start
    return tuple(groups)


def _refresh(conn: dict[str, Any]) -> None:
    """One read of a PBS: its running sync jobs and the log of each (runs in the background)."""
    pbs_id = conn["id"]
    try:
        listed = pbs.fetch_running_sync_jobs(conn)
        at = _now()
        tasks = []
        for item in listed:
            key = (pbs_id, item["upid"])
            try:
                groups = _read_groups(conn, item["upid"])
            except Exception as exc:  # unreadable log: nothing is claimed about this job
                with _lock:
                    first = key not in _warned
                    _warned.add(key)
                (logger.warning if first else logger.debug)(
                    "Sync log of %s on %s unavailable: %s", item["upid"], conn.get("name"), exc
                )
                groups = ()
            else:
                with _lock:
                    _warned.discard(key)
            tasks.append(_Task(item["upid"], item["job_id"], item["started"], groups))
    except Exception as exc:  # PBS unreachable: what is shown ages out (`_STALE`)
        with _lock:
            entry = _entries.setdefault(pbs_id, _Entry())
            first = not entry.failing
            entry.failing = True
            entry.busy = False
        (logger.warning if first else logger.debug)("Running sync jobs of %s unavailable: %s", conn.get("name"), exc)
        return
    with _lock:
        entry = _entries.setdefault(pbs_id, _Entry())
        entry.tasks, entry.good_at, entry.failing, entry.busy = tasks, at, False, False
        live = {(pbs_id, t.upid) for t in tasks}
        for key in [k for k in _warned if k[0] == pbs_id and k not in live]:
            _warned.discard(key)


def _trigger(conn: Mapping[str, Any]) -> bool:
    """Starts a background read of this PBS unless one runs or the last try is recent; True when started."""
    with _lock:
        entry = _entries.setdefault(conn["id"], _Entry())
        if entry.busy or _now() - entry.tried_at < _TTL:
            return False
        entry.busy = True
        entry.tried_at = _now()
    _run(_refresh, dict(conn))
    return True


def _fresh_tasks(pbs_id: int) -> list[_Task] | None:
    """What the last good read of this PBS found, None when there is none or it is older than `_STALE`."""
    with _lock:
        entry = _entries.get(pbs_id)
        if entry is None or entry.good_at is None or _now() - entry.good_at > _STALE:
            return None
        return list(entry.tasks)


# ── The cluster's guests ────────────────────────────────────────────────────────────────


def _side(names: Mapping[str, str], host: str, store: str, ns: str) -> str:
    return f"{names.get(host) or host} | {store}" + (f" | {ns}" if ns else "")


def _plan_storages(cluster_id: int, vm_rows: list[dict[str, Any]]) -> dict[int, str | None]:
    """vmid -> the storage the conductor settings resolve for it ("" = no backup); empty when
    the cluster has no conductor settings (the guests' own jobs then say where they back up)."""
    try:
        if not db.has_conductor_cluster(cluster_id):
            return {}
        plans, _targets = conductor_page.load_plans(cluster_id, vm_rows)
    except Exception:
        logger.exception("Plans of cluster %s not read for the offsite sync", cluster_id)
        return {}
    return {vmid: (plan.storage if plan.backup else "") for vmid, plan in plans.items()}


def for_cluster(
    cluster: Mapping[str, Any], vm_rows: list[dict[str, Any]] | None = None
) -> tuple[dict[int, dict[str, Any]], bool, bool]:
    """(vmid -> what is known of the offsite sync of each guest being copied right now: {"group", "now",
    "started", "target", "volumes", "ambiguous", "claimed"}; whether a PBS of this cluster has not been
    read yet, so the poll should come back soon; whether a sync of this cluster's stores is known to run).
    Never waits for a PBS: it starts the reads that are due and answers with the last good ones."""
    cid = cluster["id"]
    conns = db.list_pbs_connections()
    hosts = proposal_store.pbs_hosts(conns)
    targets = db.list_pve_pbs_targets(cid)
    jobs = _pull_jobs(conns, hosts, targets)
    runs, pending, oldest = _runs(conns, hosts, jobs)
    result = _match(cid, runs, conns, hosts, targets, vm_rows) if runs else {}
    with _lock:
        _cluster_cache[cid] = (oldest, result)
    return result, pending, _watching(jobs, hosts, targets)


def watching(cluster_id: int) -> bool:
    """Whether the stored job state (what the diagram shows) has a sync running that copies from a
    datastore this cluster backs up to: the page then polls every 30 s. Database only."""
    conns = db.list_pbs_connections()
    hosts = proposal_store.pbs_hosts(conns)
    targets = db.list_pve_pbs_targets(cluster_id)
    return _watching(_pull_jobs(conns, hosts, targets), hosts, targets)


def _watching(
    jobs: list[tuple[dict[str, Any], Place]], hosts: Mapping[int, str], targets: list[dict[str, Any]]
) -> bool:
    """The one rule of the page's load and of its poll (seen live: the poll left Backup Sentinel's own pulls out and
    slowed the page down to two minutes while three of them ran)."""
    if any(j.get("running_since") or j.get("running_upid") for j, _s in jobs):
        return True
    # --- stage 4: offsite --- an own pull of a route copying from one of the cluster's datastores is open
    stores = {(proposal_store.target_host(t, hosts), t["datastore"]) for t in targets}
    return any(r["kind"] == "sync" and (r.get("src_host"), r.get("src_store")) in stores for r in db.open_own_tasks())
    # --- end stage 4 ---


def peek(cluster_id: int) -> dict[int, dict[str, Any]] | None:
    """The last result for the cluster, None when the oldest good read behind it is older than
    `_PEEK_AGE` (never asks a PBS)."""
    with _lock:
        hit = _cluster_cache.get(cluster_id)
    if hit and _now() - hit[0] < _PEEK_AGE:
        return hit[1]
    return None


def _pull_jobs(
    conns: list[dict[str, Any]], hosts: Mapping[int, str], targets: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], Place]]:
    """The pull jobs (stored config) that copy from a datastore this cluster backs up to, with their source."""
    stores = {(proposal_store.target_host(t, hosts), t["datastore"]) for t in targets}
    known = {c["id"] for c in conns}
    jobs = []
    own = _own_slot_jobs(conns, hosts)  # stage 4: Backup Sentinel's pull slot jobs, as prepared for their group
    for job in [j for j in db.list_pbs_sync_jobs() if (j["pbs_id"], j["job_id"]) not in own] + list(own.values()):
        source = job_source(job, hosts) if job.get("direction") == "pull" else None
        if source and source[:2] in stores and job["pbs_id"] in known:
            jobs.append((job, source))
    return jobs


# --- stage 4: offsite ---
def _own_slot_jobs(conns: list[dict[str, Any]], hosts: Mapping[int, str]) -> dict[tuple[int, str], dict[str, Any]]:
    """(pbs_id, job id) -> a job-like dict per pull slot of a route: its prepared namespaces, the route's remote
    and source. It replaces the stored row of the same job (the hourly job sync stores it without the group's
    namespaces, or not yet at all), so "offsite läuft" follows Backup Sentinel's own pulls from their first minute."""
    slots = db.list_pull_slots()
    if not slots:
        return {}
    routes = {r["id"]: r for r in db.list_conductor_routes()}
    ids_by_host: dict[str, list[int]] = {}
    for conn in sorted(conns, key=lambda c: c["id"]):
        if conn["id"] in hosts:
            ids_by_host.setdefault(hosts[conn["id"]], []).append(conn["id"])
    out: dict[tuple[int, str], dict[str, Any]] = {}
    for slot in slots:
        route = routes.get(slot["route_id"])
        if route is None:
            continue
        src_ids = ids_by_host.get(route["src_host"], [])
        for pbs_id in ids_by_host.get(slot["pbs_host"], []):
            out[(pbs_id, slot["job_id"])] = {
                "pbs_id": pbs_id,
                "job_id": slot["job_id"],
                "direction": "pull",
                "store": slot["store"],
                "ns": slot["ns"] or "",
                "remote_name": route["remote_name"],
                "remote_host": route["src_host"],
                "remote_pbs_id": src_ids[0] if src_ids else None,
                "remote_fingerprint": "",
                "remote_store": route["src_store"],
                "remote_ns": slot["remote_ns"] or "",
                "schedule": "",
                "running_since": None,
                "running_upid": None,
            }
    return out


# --- end stage 4 ---


def _runs(
    conns: list[dict[str, Any]], hosts: Mapping[int, str], jobs: list[tuple[dict[str, Any], Place]]
) -> tuple[list[Running], bool, float]:
    """The running jobs among `jobs` (from the last good reads of their PBS), whether one of those PBS
    has not been read yet, and the time of the oldest good read behind the answer."""
    by_id = {c["id"]: c for c in conns}
    pending = False
    oldest = _now()
    tasks: dict[int, list[_Task]] = {}
    for pbs_id in sorted({job["pbs_id"] for job, _source in jobs}):
        _trigger(by_id[pbs_id])
        fresh = _fresh_tasks(pbs_id)
        if fresh is None:
            # Not read yet, or the last good read is too old to show (nobody asked for a while; seen live: the
            # first poll after a quiet spell said "nothing runs" and the page came back two minutes later): the
            # read just started answers on the next poll. A PBS that fails is not waited for.
            with _lock:
                entry = _entries.get(pbs_id)
                pending = pending or entry is None or not entry.failing
            continue
        tasks[pbs_id] = fresh
        with _lock:
            oldest = min(oldest, _entries[pbs_id].good_at or oldest)
    runs = []
    for job, source in jobs:
        for task in tasks.get(job["pbs_id"], []):
            if task.job_id == job["job_id"] and task.groups:
                runs.append(
                    Running(
                        job["pbs_id"], hosts.get(job["pbs_id"], ""), job, task.upid, task.started, source, task.groups
                    )
                )
    return runs, pending, oldest


def _there(run: Running, now: SyncNow) -> set[str]:
    """The index files the target already lists for the snapshot this pull copies (an earlier, aborted run
    left them): from the last listing of the target, nothing is asked of a PBS. Only where the group lands in
    the job's own target namespace (a sub-namespace of the source is left alone: nothing is claimed)."""
    remote_ns = str(run.job.get("remote_ns") or "")
    if now.source_ns is not None and now.source_ns != remote_ns:
        return set()
    try:
        at = int(datetime.fromisoformat(now.snapshot.replace("Z", "+00:00")).timestamp())
        return set(db.snapshot_archive_sizes([run.pbs_id], run.job["store"], run.job.get("ns") or "", now.group, at))
    except Exception:
        logger.debug("Archives already at the target unreadable", exc_info=True)
        return set()


def _match(
    cid: int,
    runs: list[Running],
    conns: list[dict[str, Any]],
    hosts: Mapping[int, str],
    targets: list[dict[str, Any]],
    vm_rows: list[dict[str, Any]] | None,
) -> dict[int, dict[str, Any]]:
    rows = vm_rows if vm_rows is not None else db.vm_governance_rows(cid)
    plan_storage = _plan_storages(cid, rows)
    job_storages = db.job_storages_by_vmid(cid)
    names = pbs_topology.display_names(conns)
    pairs = [(run, now) for run in runs for now in run.groups]
    matched: list[tuple[Running, SyncNow, dict[str, Any]]] = []
    for row in rows:  # a guest gone from the cluster too: its last backup is still pulled (one row per vmid)
        planned = plan_storage.get(row["vmid"])
        storages = [planned] if planned else ([] if planned == "" else job_storages.get(row["vmid"], []))
        places = guest_places(storages, targets, hosts)
        group = guest_group(row)
        for run, now in pairs:
            if run.source and is_match(run.source, now, group, places):
                matched.append((run, now, row))
                break
    if not matched:
        return {}
    others = db.guests_backing_up_to_pbs([row["vmid"] for _run, _now_, row in matched], cid)
    result: dict[int, dict[str, Any]] = {}
    for run, now, row in matched:
        assert run.source
        ambiguous = any(
            o["vmid"] == row["vmid"]
            and is_match(
                run.source,
                now,
                guest_group(o),
                {(proposal_store.target_host(o, hosts), o["datastore"], o.get("namespace") or "")},
            )
            for o in others
        )
        result[row["vmid"]] = {
            "group": guest_group(row),
            "now": now,
            "started": now.started_at or run.started,
            "target": _side(names, run.pbs_host, run.job["store"], run.job.get("ns") or ""),
            "volumes": volume_rows(
                row.get("guest_type") or "qemu", row.get("disks") or [], now, not ambiguous, _there(run, now)
            ),
            "ambiguous": ambiguous,
            # Whether the volumes still to come are known (else the list is only what the log says).
            "claimed": now.complete and not ambiguous,
        }
    return result
