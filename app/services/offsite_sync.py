"""Which guests are being synced offsite right now, and how far each of their volumes is.

Read-only. The pulling PBS's running sync jobs (one task list per PBS) and the tail of
each job's task log (parsed by `sync_log`) say which group is being copied and which of its
archives are done; the job's stored config says from which host, datastore and namespace.
A guest of a cluster is matched by the place its backups land in and its group.

Everything asked of a PBS is cached for `_TTL` seconds, asked without retries and with a
short timeout, so the cluster page's poll never waits for a PBS that does not answer.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app import db
from app.services import job_view, pbs, pbs_topology
from app.services.conductor import page as conductor_page
from app.services.conductor import proposal_store
from app.services.sync_log import SyncNow, parse

logger = logging.getLogger(__name__)

Place = tuple[str, str, str]  # (PBS host, datastore, namespace)

_TTL = 20.0  # a PBS is asked about a task at most this often
_SHOW_AGE = 150.0  # how old a cluster's result may be to be drawn when its page loads
_WINDOW = 300  # log lines per read
_MAX_READS = 3  # reads to find the current group's `start sync`

_lock = threading.Lock()
_task_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}  # pbs id -> running sync jobs
_log_cache: dict[str, tuple[float, SyncNow | None]] = {}  # upid -> what the log says
_cluster_cache: dict[int, tuple[float, dict[int, dict[str, Any]]]] = {}  # cluster id -> result


def clear() -> None:
    with _lock:
        _task_cache.clear()
        _log_cache.clear()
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
    """Whether the group `now` is copying is this guest's: same host and datastore, the namespace
    the log names (else any namespace below the job's source namespace) and the same group."""
    if now.group != group:
        return False
    for host, store, ns in places:
        if (host, store) != source[:2]:
            continue
        if now.source_ns is not None:
            if ns == now.source_ns:
                return True
        elif _under(ns, source[2]):
            return True
    return False


_DRIVE_RE = re.compile(r"^drive-([a-z]+\d+)(?:-backup)?\.img\.fidx$")
_ROOT_ARCHIVES = ("root.pxar.didx", "root.mpxar.didx", "root.ppxar.didx")


def dev_of(archive: str) -> str | None:
    """The guest config key an archive belongs to: drive-scsi4.img.fidx -> scsi4,
    drive-tpmstate0-backup.img.fidx -> tpmstate0."""
    match = _DRIVE_RE.match(archive)
    return match.group(1) if match else None


def volume_rows(
    guest_type: str, disks: list[dict[str, Any]], now: SyncNow, claim_pending: bool = True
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
            rows.append({"key": "root", "state": "done", "size": size, "rate": rate, "extra": False})
        elif running in _ROOT_ARCHIVES or parts:
            rows.append({"key": "root", "state": "running", "size": "", "rate": "", "extra": False})
        elif claim:
            rows.append({"key": "root", "state": "pending", "size": "", "rate": "", "extra": False})
    else:
        by_dev = {dev_of(name): (name, value) for name, value in done.items() if dev_of(name)}
        for disk in disks:
            if disk.get("in_backup") is False:
                continue
            dev = disk["dev"]
            if dev in by_dev:
                size, rate = by_dev[dev][1]
                rows.append({"key": dev, "state": "done", "size": size, "rate": rate, "extra": False})
                known.add(by_dev[dev][0])
            elif running and dev_of(running) == dev:
                rows.append({"key": dev, "state": "running", "size": "", "rate": "", "extra": False})
                known.add(running)
            elif claim:
                rows.append({"key": dev, "state": "pending", "size": "", "rate": "", "extra": False})
    for name, (size, rate) in done.items():
        if name not in known:
            rows.append({"key": name, "state": "done", "size": size, "rate": rate, "extra": True})
    if running and running not in known:
        rows.append({"key": running, "state": "running", "size": "", "rate": "", "extra": True})
    return rows


# ── Reading the PBS ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Running:
    """A pull sync job that is running now."""

    pbs_id: int
    pbs_host: str
    job: Mapping[str, Any]
    upid: str
    started: datetime | None
    source: Place | None
    now: SyncNow | None  # the group in flight (None: between groups, or the log is unreadable)


def _running_jobs(conn: Mapping[str, Any]) -> list[dict[str, Any]]:
    with _lock:
        hit = _task_cache.get(conn["id"])
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]
    try:
        jobs = pbs.fetch_running_sync_jobs(dict(conn))
    except Exception as exc:  # PBS unreachable: the page keeps what it shows
        logger.warning("Running sync jobs of %s unavailable: %s", conn.get("name"), exc)
        jobs = hit[1] if hit and time.monotonic() - hit[0] < _SHOW_AGE else []
    with _lock:
        _task_cache[conn["id"]] = (time.monotonic(), jobs)
    return jobs


def _progress(conn: Mapping[str, Any], upid: str) -> SyncNow | None:
    with _lock:
        hit = _log_cache.get(upid)
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]
    lines: list[str] = []
    before: int | None = None
    now: SyncNow | None = None
    try:
        for _ in range(_MAX_READS):
            texts, start, _finished = pbs.task_log_window(dict(conn), upid, before=before, lines=_WINDOW)
            lines = texts + lines
            now = parse(lines)
            if now is None or now.complete or start == 0:
                break
            before = start
    except Exception as exc:
        logger.warning("Sync log of %s unavailable: %s", upid, exc)
        now = hit[1] if hit and time.monotonic() - hit[0] < _SHOW_AGE else None
    with _lock:
        _log_cache[upid] = (time.monotonic(), now)
    return now


def collect() -> list[Running]:
    """Every pull sync job running on a registered PBS, with the group it is copying."""
    jobs = [j for j in db.list_pbs_sync_jobs() if j.get("direction") == "pull"]
    by_pbs: dict[int, dict[str, dict[str, Any]]] = {}
    for job in jobs:
        by_pbs.setdefault(job["pbs_id"], {})[job["job_id"]] = job
    if not by_pbs:
        return []
    conns = {c["id"]: c for c in db.list_pbs_connections()}
    hosts = proposal_store.pbs_hosts(list(conns.values()))
    found: list[Running] = []
    for pbs_id, configs in by_pbs.items():
        conn = conns.get(pbs_id)
        if not conn:
            continue
        for task in _running_jobs(conn):
            job = configs.get(task["job_id"])
            if job:
                source = job_source(job, hosts)
                progress = _progress(conn, task["upid"])
                found.append(
                    Running(pbs_id, hosts.get(pbs_id, ""), job, task["upid"], task["started"], source, progress)
                )
    live = {r.upid for r in found}
    with _lock:
        for upid in [u for u in _log_cache if u not in live]:
            del _log_cache[upid]
    return found


# ── The cluster's guests ────────────────────────────────────────────────────────────────


def _side(names: Mapping[str, str], host: str, store: str, ns: str) -> str:
    return f"{names.get(host) or host}/{store}" + (f"/{ns}" if ns else "")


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


def for_cluster(cluster: Mapping[str, Any], vm_rows: list[dict[str, Any]] | None = None) -> dict[int, dict[str, Any]]:
    """vmid -> what is known of the offsite sync of each guest being copied right now: {"group",
    "now", "started", "target", "volumes", "ambiguous", "claimed"}. Cached per cluster."""
    cid = cluster["id"]
    result = _compute(cluster, vm_rows)
    with _lock:
        _cluster_cache[cid] = (time.monotonic(), result)
    return result


def peek(cluster_id: int) -> dict[int, dict[str, Any]] | None:
    """The last result for the cluster if it is recent, else None (never asks a PBS)."""
    with _lock:
        hit = _cluster_cache.get(cluster_id)
    if hit and time.monotonic() - hit[0] < _SHOW_AGE:
        return hit[1]
    return None


def _compute(cluster: Mapping[str, Any], vm_rows: list[dict[str, Any]] | None) -> dict[int, dict[str, Any]]:
    cid = cluster["id"]
    runs = [r for r in collect() if r.now and r.source]
    if not runs:
        return {}
    conns = db.list_pbs_connections()
    hosts = proposal_store.pbs_hosts(conns)
    targets = db.list_pve_pbs_targets(cid)
    stores = {(proposal_store.target_host(t, hosts), t["datastore"]) for t in targets}
    runs = [r for r in runs if r.source and r.source[:2] in stores]
    if not runs:
        return {}
    rows = vm_rows if vm_rows is not None else db.vm_governance_rows(cid)
    plan_storage = _plan_storages(cid, rows)
    job_storages = db.job_storages_by_vmid(cid)
    names = pbs_topology.display_names(conns)
    matched: list[tuple[Running, dict[str, Any]]] = []
    for row in rows:
        if row.get("vm_gone") or row.get("missing_since"):
            continue
        planned = plan_storage.get(row["vmid"])
        storages = [planned] if planned else ([] if planned == "" else job_storages.get(row["vmid"], []))
        places = guest_places(storages, targets, hosts)
        group = guest_group(row)
        for run in runs:
            if run.source and run.now and is_match(run.source, run.now, group, places):
                matched.append((run, row))
                break
    if not matched:
        return {}
    others = db.guests_backing_up_to_pbs([row["vmid"] for _run, row in matched], cid)
    result: dict[int, dict[str, Any]] = {}
    for run, row in matched:
        assert run.now and run.source
        group = guest_group(row)
        ambiguous = any(
            o["vmid"] == row["vmid"]
            and is_match(
                run.source,
                run.now,
                guest_group(o),
                {(proposal_store.target_host(o, hosts), o["datastore"], o.get("namespace") or "")},
            )
            for o in others
        )
        result[row["vmid"]] = {
            "group": group,
            "now": run.now,
            "started": run.started,
            "target": _side(names, run.pbs_host, run.job["store"], run.job.get("ns") or ""),
            "volumes": volume_rows(row.get("guest_type") or "qemu", row.get("disks") or [], run.now, not ambiguous),
            "ambiguous": ambiguous,
            # Whether the volumes still to come are known (else the list is only what the log says).
            "claimed": run.now.complete and not ambiguous,
        }
    return result
