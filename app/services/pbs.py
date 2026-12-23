from __future__ import annotations

import hashlib
import json
import logging
import re
import ssl
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib import parse

from app.i18n import ts
from app.services.api_client import APIError, api_get_bytes, api_get_json, api_get_payload
from app.services.backup_location import connection_location
from app.services.vzdump_log import guest_name_from_notes

logger = logging.getLogger(__name__)


class PBSSyncError(APIError):
    pass


def pbs_auth_header(conn: dict[str, Any]) -> str:
    """The Authorization header value of a PBS connection (the one place that builds it)."""
    return f"PBSAPIToken={conn['api_token_id']}:{conn['api_token_secret']}"


def _pbs_get_payload(conn: dict[str, Any], path: str, **kwargs: Any) -> dict[str, Any]:
    auth_header = pbs_auth_header(conn)
    try:
        return api_get_payload(conn["api_url"].rstrip("/"), path, auth_header, label="PBS", **kwargs)
    except APIError as exc:
        failure = PBSSyncError(str(exc))
        failure.status = exc.status  # a 403 and a 404 are told apart by the callers
        raise failure from exc


def _pbs_get_bytes(conn: dict[str, Any], path: str, **kwargs: Any) -> bytes:
    """A file from the PBS as it lies there (e.g. a snapshot's index file)."""
    auth_header = pbs_auth_header(conn)
    try:
        return api_get_bytes(conn["api_url"].rstrip("/"), path, auth_header, label="PBS", **kwargs)
    except APIError as exc:
        failure = PBSSyncError(str(exc))
        failure.status = exc.status
        raise failure from exc


def _pbs_get_json(
    base_url: str,
    path: str,
    token_id: str,
    token_secret: str,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    auth_header = pbs_auth_header({"api_token_id": token_id, "api_token_secret": token_secret})
    try:
        return api_get_json(base_url, path, auth_header, label="PBS", **kwargs)
    except APIError as exc:
        failure = PBSSyncError(str(exc))
        failure.status = exc.status
        raise failure from exc


def _is_encrypted(files: list[dict[str, Any]] | None) -> bool | None:
    """Determine encryption state from PBS snapshot file list."""
    if not files:
        return None
    data_files = [
        f
        for f in files
        if isinstance(f, dict) and not str(f.get("filename", "")).endswith((".log.blob", ".catalog.pcat1.didx"))
    ]
    if not data_files:
        return None
    # A running backup has no manifest yet: PBS lists its files without
    # crypt-mode. That is "not known yet", not "unencrypted".
    modes = {str(f.get("crypt-mode") or "") for f in data_files}
    if "encrypt" in modes:
        return True
    if modes <= {"none", "sign-only"}:
        return False
    return None


def fetch_pbs_datastores(conn: dict[str, Any]) -> tuple[list[str], str, bool]:
    """Fetch the list of datastore names from PBS.

    Tries three API endpoints in order and returns the first that yields results.
    Returns (names, debug_info, ok) so callers can include raw response in sync
    logs; `ok` is False when no names were found and an endpoint errored.
    """
    base_url = conn["api_url"].rstrip("/")
    token_id = conn["api_token_id"]
    token_secret = conn["api_token_secret"]

    endpoints = [
        ("/api2/json/admin/datastore", "name"),
        ("/api2/json/config/datastore", "name"),
        ("/api2/json/status/datastore-usage", "store"),
    ]

    debug_lines: list[str] = []
    had_error = False
    for path, key in endpoints:
        try:
            data = _pbs_get_json(base_url, path, token_id, token_secret)
            raw = json.dumps(data, default=str)[:500]
            debug_lines.append(f"{path}: {len(data)} entries, raw={raw}")
            logger.info("PBS %s %s: %d entries", base_url, path, len(data))
            if data:
                names: list[str] = []
                for entry in data:
                    name = entry.get(key) or entry.get("store") or entry.get("name")
                    if name:
                        names.append(str(name))
                if names:
                    return names, " | ".join(debug_lines), True
        except PBSSyncError as exc:
            had_error = True
            debug_lines.append(f"{path}: ERROR {exc}")
            logger.warning("PBS %s %s failed: %s", base_url, path, exc)

    return [], " | ".join(debug_lines), not had_error


def fetch_pbs_namespaces(conn: dict[str, Any], datastore: str, extra: Iterable[str] = ()) -> list[str]:
    """Namespaces of a datastore this connection covers.

    Without a configured namespace the root is read, as other namespaces may
    hold other clusters' guests with the same VMIDs; with one (e.g. the target
    of a pull sync) it and its children. `extra` adds namespaces known to hold
    this cluster's copies — sync jobs writing there from its own datastores —
    with their children, if present on this datastore."""
    scope = str(conn.get("namespace") or "")
    extra = sorted({ns for ns in extra if ns})
    if not scope and not extra:
        return [""]
    rows = _pbs_get_json(
        conn["api_url"].rstrip("/"),
        f"/api2/json/admin/datastore/{parse.quote(datastore, safe='')}/namespace",
        conn["api_token_id"],
        conn["api_token_secret"],
    )
    available = {str(row.get("ns") or "") for row in rows}

    def covered(ns: str, root: str) -> bool:
        return ns == root or ns.startswith(f"{root}/")

    wanted = {ns for ns in available if any(covered(ns, root) for root in [scope] if scope)}
    if not scope:
        wanted.add("")
    wanted |= {ns for ns in available if any(covered(ns, root) for root in extra)}
    return sorted(wanted)


def _guest_snapshots(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The VM and container snapshots of a namespace listing. One still being
    written (no size yet) is kept with `finished` False; the space accounting
    leaves it out, the conductor sees a backup in progress."""
    result: list[dict[str, Any]] = []
    for snap in rows:
        try:
            indexes = [
                f
                for f in snap.get("files") or []
                if isinstance(f, dict) and str(f.get("filename") or "").endswith((".fidx", ".didx"))
            ]
            verification = snap.get("verification") if isinstance(snap.get("verification"), dict) else {}
            row = {
                "backup_type": str(snap["backup-type"]),
                "backup_id": str(snap["backup-id"]),
                "backup_time": int(snap["backup-time"]),
                "guest_name": guest_name_from_notes(snap.get("comment")),
                # The index files: which chunks the snapshot consists of.
                "archives": [str(f["filename"]) for f in indexes],
                "index_bytes": sum(int(f.get("size") or 0) for f in indexes),
                "finished": snap.get("size") is not None,
                "size_bytes": int(snap["size"]) if snap.get("size") is not None else None,
                "archive_sizes": {str(f["filename"]): int(f.get("size") or 0) for f in indexes} or None,
                # Verification as THIS datastore's manifest records it; a pull
                # copies the source's, so the task's UPID tells where it ran.
                "verify_state": str(verification.get("state") or "") or None,
                "verify_upid": str(verification.get("upid") or "") or None,
                "encrypted": _is_encrypted(snap.get("files")),
                # Never pruned. A pull does not carry it (seen live): the conductor sets it on the copy.
                "protected": bool(snap.get("protected", False)),
            }
        except KeyError, TypeError, ValueError:
            continue
        if row["backup_type"] in ("vm", "ct"):
            result.append(row)
    return result


def fetch_pbs_backups(
    conn: dict[str, Any],
    vmids: set[int],
    cutoff: datetime | None = None,
    datastore: str = "",
    extra_namespaces: Iterable[str] = (),
    listing: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Query PBS directly for backup snapshots in a specific datastore.

    `listing` receives, per (datastore, namespace) read, every guest snapshot
    there (unfinished ones marked) — of any cluster, however old (app.services.pbs_space)."""
    base_url = conn["api_url"].rstrip("/")
    token_id = conn["api_token_id"]
    token_secret = conn["api_token_secret"]
    conn_label = f"{base_url}/{datastore}"

    snapshots: list[tuple[str, dict[str, Any]]] = []
    try:
        for namespace in fetch_pbs_namespaces(conn, datastore, extra_namespaces):
            rows = _pbs_get_json(
                base_url,
                f"/api2/json/admin/datastore/{parse.quote(datastore, safe='')}/snapshots",
                token_id,
                token_secret,
                query={"ns": namespace} if namespace else None,
            )
            snapshots.extend((namespace, snap) for snap in rows)
            if listing is not None:
                listing[(datastore, namespace)] = _guest_snapshots(rows)
    except PBSSyncError as exc:
        logger.error("PBS fetch failed for %s: %s", conn_label, exc)
        raise

    logger.info("PBS %s: %d total snapshots", conn_label, len(snapshots))

    events: list[dict[str, Any]] = []
    skipped_vmid = skipped_old = skipped_unfinished = 0

    for namespace, snap in snapshots:
        backup_type = str(snap.get("backup-type") or "")
        if backup_type not in ("vm", "ct"):
            continue

        try:
            vmid = int(snap["backup-id"])
        except KeyError, TypeError, ValueError:
            continue

        if vmids and vmid not in vmids:
            skipped_vmid += 1
            continue

        ts_raw = snap.get("backup-time")
        if ts_raw is None:
            continue
        try:
            started_at = datetime.fromtimestamp(int(ts_raw), UTC).replace(second=0, microsecond=0)
        except TypeError, ValueError, OSError:
            continue

        if cutoff is not None and started_at < cutoff:
            skipped_old += 1
            continue

        size_bytes: int | None = None
        try:
            if snap.get("size") is not None:
                size_bytes = int(snap["size"])
        except TypeError, ValueError:
            pass
        # PBS knows a snapshot's size only from its manifest, written last — a
        # snapshot still being synced (or backed up) has none yet. It is no copy
        # until then: it must neither count as one nor be offered for a restore.
        if size_bytes is None:
            skipped_unfinished += 1
            continue

        encrypted = _is_encrypted(snap.get("files"))

        verify_state: str | None = None
        verification = snap.get("verification")
        if isinstance(verification, dict):
            vs = str(verification.get("state") or "")
            verify_state = vs if vs else None

        events.append(
            {
                "vmid": vmid,
                "upid": "",
                "started_at": started_at,
                "finished_at": None,
                "duration_seconds": None,
                "size_bytes": size_bytes,
                "encrypted": encrypted,
                "verify_state": verify_state,
                "status": "ok",
                "storage": "/".join(filter(None, (conn.get("name") or base_url, datastore, namespace))),
                "guest_name": guest_name_from_notes(snap.get("comment")),
                "location": connection_location(conn, datastore, namespace),
            }
        )

    logger.info(
        "PBS %s: %d events for %d VMs (skipped: %d not-in-cluster, %d too-old, %d unfinished)",
        conn_label,
        len(events),
        len({e["vmid"] for e in events}),
        skipped_vmid,
        skipped_old,
        skipped_unfinished,
    )
    return events


def fetch_all_pbs_backups(
    conn: dict[str, Any],
    vmids: set[int],
    cutoff: datetime | None = None,
    extra_namespaces: Mapping[str, Iterable[str]] | None = None,
    listing: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Fetch backups from all datastores on this PBS.

    Returns (events, log_lines, complete); `complete` is False when the
    datastore list or any datastore could not be read.
    """
    log_lines: list[str] = []

    datastores, _debug_info, complete = fetch_pbs_datastores(conn)
    if not datastores:
        log_lines.append(ts("synclog.pbs_no_datastores"))
        return [], log_lines, complete

    log_lines.append(ts("synclog.pbs_datastores", names=", ".join(datastores)))
    all_events: list[dict[str, Any]] = []

    for ds in datastores:
        place = " | ".join(p for p in (conn.get("name"), ds) if p)  # never a datastore without its PBS
        try:
            events = fetch_pbs_backups(
                conn,
                vmids,
                cutoff,
                datastore=ds,
                extra_namespaces=(extra_namespaces or {}).get(ds, ()),
                listing=listing,
            )
            all_events.extend(events)
            log_lines.append(ts("synclog.pbs_datastore_done", ds=place, count=len(events)))
        except PBSSyncError as exc:
            complete = False
            log_lines.append(ts("synclog.pbs_datastore_failed", ds=place, error=exc))
            logger.error("PBS datastore %s/%s failed: %s", conn["api_url"], ds, exc)

    pbs_vmids = {e["vmid"] for e in all_events}
    log_lines.append(ts("synclog.pbs_total", events=len(all_events), vms=len(pbs_vmids)))
    return all_events, log_lines, complete


def _timestamp(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value), UTC) if value else None
    except TypeError, ValueError, OSError:
        return None


def _upid_start(upid: Any) -> datetime | None:
    """Start time of a PBS task from its UPID
    (UPID:node:pid:pstart:task_id:starttime:type:id:user:, hex fields)."""
    parts = str(upid or "").split(":")
    try:
        return datetime.fromtimestamp(int(parts[5], 16), UTC) if len(parts) > 5 and parts[0] == "UPID" else None
    except ValueError, OSError:
        return None


_SYNC_PERCENT_RE = re.compile(r"percentage done:\s*([\d.]+)\s*%")


# Enough log lines to hold the latest "percentage done" and the end marker.
_SYNC_LOG_TAIL = 200


def _task_log_tail(conn: dict[str, Any], upid: str, lines: int, **kwargs: Any) -> tuple[list[str], bool]:
    """(last log lines, finished) of a PBS task. Reads only the end: a long
    task's log has many thousands of lines.

    PBS's task log API answers with the line count ("total", lines numbered
    from 1, `start` skips lines below it) and, with test-status, whether the
    task is still "active"; the node in the path is not used (the UPID names it).
    """
    path = f"/api2/json/nodes/localhost/tasks/{parse.quote(upid, safe='')}/log"
    head = _pbs_get_payload(conn, path, query={"start": "0", "limit": "1", "test-status": "1"}, retries=0, **kwargs)
    total = head.get("total")
    if isinstance(total, int):
        start = max(0, total - lines)
        rows = _pbs_get_payload(conn, path, query={"start": str(start), "limit": str(lines)}, retries=0, **kwargs).get(
            "data"
        )
    else:  # no line count reported: read it all
        rows = _pbs_get_payload(conn, path, query={"start": "0", "limit": "100000"}, retries=0, **kwargs).get("data")
    texts = [str(row.get("t") or "") for row in rows] if isinstance(rows, list) else []
    active = head.get("active")
    # Older PBS without "active": a finished task's log ends with "TASK OK/ERROR".
    finished = active is False if isinstance(active, bool) else (bool(texts) and texts[-1].startswith("TASK "))
    return texts, finished


# Asked from an open page's poll, no retries: a PBS that does not answer holds nothing up.
SYNC_LOG_TIMEOUT = 5.0


def fetch_running_sync_jobs(conn: dict[str, Any], timeout: float = SYNC_LOG_TIMEOUT) -> list[dict[str, Any]]:
    """The sync jobs running on this PBS now: {"upid", "job_id", "started"}. The job id is the
    last part of the task's worker id ("<remote>:<remote-store>:<store>:<ns>:<job-id>"); the
    job's remote, stores and namespaces come from its stored config, not from this id."""
    payload = _pbs_get_payload(
        conn, "/api2/json/nodes/localhost/tasks", query={"running": "1", "limit": "0"}, retries=0, timeout=timeout
    )
    rows = payload.get("data")
    jobs = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("endtime") or str(row.get("worker_type") or "") != "syncjob":
            continue
        upid = str(row.get("upid") or "")
        job_id = str(row.get("worker_id") or "").rsplit(":", 1)[-1]
        if upid and job_id:
            jobs.append(
                {"upid": upid, "job_id": job_id, "started": _timestamp(row.get("starttime")) or _upid_start(upid)}
            )
    return jobs


def task_log_window(
    conn: dict[str, Any], upid: str, *, before: int | None, lines: int, timeout: float = SYNC_LOG_TIMEOUT
) -> tuple[list[str], int, bool]:
    """(texts, index of the first text, finished) of the `lines` log lines of a task that end
    before line `before` (None: the end of the log). Reads only that window; read-only GETs, no retries."""
    path = f"/api2/json/nodes/localhost/tasks/{parse.quote(upid, safe='')}/log"
    finished = False
    if before is None:
        head = _pbs_get_payload(
            conn, path, query={"start": "0", "limit": "1", "test-status": "1"}, retries=0, timeout=timeout
        )
        total = head.get("total")
        active = head.get("active")
        finished = active is False if isinstance(active, bool) else False
        before = total if isinstance(total, int) else 0
    start = max(0, before - lines)
    rows = _pbs_get_payload(
        conn, path, query={"start": str(start), "limit": str(max(1, before - start))}, retries=0, timeout=timeout
    ).get("data")
    texts = [str(row.get("t") or "") for row in rows] if isinstance(rows, list) else []
    return texts, start, finished


def sync_task_state(conn: dict[str, Any], upid: str) -> tuple[float | None, bool]:
    """(percent done, finished) of a sync task, from the end of its task log
    ("percentage done: 45.31% (9/20 groups, …)")."""
    texts, finished = _task_log_tail(conn, upid, _SYNC_LOG_TAIL)
    for text in reversed(texts):
        match = _SYNC_PERCENT_RE.search(text)
        if match:
            return round(float(match.group(1)), 2), finished
    return None, finished


_PULL_ARCHIVE_RE = re.compile(r"\]: \S+/(\S+): sync archive\s*$")
_PULL_DONE_RE = re.compile(
    r"\]: \S+/(\S+): downloaded ([\d.]+) (B|KiB|MiB|GiB|TiB|PiB) \(([\d.]+) (B|KiB|MiB|GiB|TiB|PiB)/s\)"
)
_BINARY = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4, "PiB": 1024**5}


def pull_state(conn: dict[str, Any], upid: str) -> dict[str, Any]:
    """Where a running pull is, from the end of its task log. PBS logs nothing while it pulls an archive: only
    its start ("...Z/drive-scsi0.img.fidx: sync archive") and, when it is through, what it fetched
    ("... downloaded 9.341 GiB (2.484 MiB/s)"). So: {"finished", "archive" (the one being pulled now, absent
    between two), "since" (when it started), "done": [{"archive", "bytes", "rate"}, ...] in the log's order}."""
    texts, finished = _task_log_tail(conn, upid, _SYNC_LOG_TAIL, timeout=MAINTENANCE_TIMEOUT)
    state: dict[str, Any] = {"finished": finished, "done": []}
    for text in texts:
        if started := _PULL_ARCHIVE_RE.search(text):
            state |= {"archive": started.group(1), "since": _log_time(text)}
        elif done := _PULL_DONE_RE.search(text):
            state["done"].append(
                {
                    "archive": done.group(1),
                    "bytes": int(float(done.group(2)) * _BINARY[done.group(3)]),
                    "rate": int(float(done.group(4)) * _BINARY[done.group(5)]),
                }
            )
            if state.get("archive") == done.group(1):
                state.pop("archive"), state.pop("since")
        elif ": sync done" in text or ": start sync" in text:  # between two snapshots: nothing is being pulled
            state.pop("archive", None), state.pop("since", None)
    return state


_PULL_LINE_RE = re.compile(r"\]: (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)/(\S+\.[fd]idx): (sync archive\s*$|downloaded )")
PULL_FETCHED_LINES = 2000  # a pull of one group logs two lines per volume and snapshot


def pull_fetched(texts: Iterable[str]) -> list[dict[str, Any]]:
    """What a pull fetched, volume by volume, from its whole log: [{"snapshot" (backup time, epoch), "archive",
    "bytes", "rate", "done"}] in the log's order. "done" False: the volume the pull was at when it ended (an
    abort at the window's end) - PBS keeps the chunks fetched of it, how many is not logged. Volumes a resumed
    pull passes without a line (their index is at the target) are not in it: the run before names them."""
    out: list[dict[str, Any]] = []
    open_at: dict[tuple[int, str], int] = {}
    for text in texts:
        line = _PULL_LINE_RE.search(text)
        if not line:
            continue
        try:
            snapshot = int(datetime.fromisoformat(line.group(1).replace("Z", "+00:00")).timestamp())
        except ValueError:
            continue
        key = (snapshot, line.group(2))
        if line.group(3).startswith("sync archive"):
            if key not in open_at:
                open_at[key] = len(out)
                out.append({"snapshot": snapshot, "archive": key[1], "bytes": 0, "rate": 0, "done": False})
        elif done := _PULL_DONE_RE.search(text):
            entry = {
                "snapshot": snapshot,
                "archive": key[1],
                "bytes": int(float(done.group(2)) * _BINARY[done.group(3)]),
                "rate": int(float(done.group(4)) * _BINARY[done.group(5)]),
                "done": True,
            }
            if key in open_at:
                out[open_at[key]] = entry
            else:
                open_at[key] = len(out)
                out.append(entry)
    return out


def fetch_pull_fetched(conn: dict[str, Any], upid: str, timeout: float = 8.0) -> list[dict[str, Any]]:
    """`pull_fetched` of an ended pull's log (its last PULL_FETCHED_LINES lines). Read-only GETs, no retries."""
    texts, _first, _finished = task_log_window(conn, upid, before=None, lines=PULL_FETCHED_LINES, timeout=timeout)
    return pull_fetched(texts)


# Garbage collection and verification, as PBS names the tasks.
MAINTENANCE_TYPES = {
    "garbage_collection": "gc",
    "verificationjob": "verify",
    "verify": "verify",
    "verify_group": "verify",
    "verify_snapshot": "verify",
}
# Asked from an open page's poll: a PBS that does not answer must not hold it up.
MAINTENANCE_TIMEOUT = 8.0

_VERIFY_PERCENT_RE = re.compile(
    r"percentage done:\s*([\d.]+)%\s*\((\d+)/(\d+) (groups|snapshots)(?:, (\d+)/(\d+) snapshots in group #\d+)?\)"
)
_VERIFY_GROUP_COUNT_RE = re.compile(r"(?:^|: )verify group [^:\s]+:(\S+) \((\d+) snapshots?\)")
_VERIFY_GROUP_RE = re.compile(r"^verify group [^:\s]+:(\S+) \(\d+ snapshots?\)")
# One snapshot's verify in the log: its header, one "check" per archive and, for an index, what was read.
_VERIFY_SNAP_RE = re.compile(r"(?:^|: )verify [^:\s]+:(\S+/(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ))\s*$")
_VERIFY_CHECK_RE = re.compile(r"(?:^|: )\s*check (\S+)\s*$")
_VERIFY_DONE_RE = re.compile(
    r"verified ([\d.]+)/([\d.]+) MiB in ([\d.]+) seconds, speed ([\d.]+)/([\d.]+) MiB/s \((\d+) errors?\)"
)
_MIB = 1024 * 1024


def _recent_rate(rows: Any, key: str, points: int = 5) -> float | None:
    """The mean of the last `points` values PBS recorded under `key` (per second), None when it recorded none."""
    values = (
        [float(r[key]) for r in rows if isinstance(r, dict) and r.get(key) is not None]
        if isinstance(rows, list)
        else []
    )
    return sum(values[-points:]) / len(values[-points:]) if values else None


def fetch_measured_io(
    conn: dict[str, Any], store: str, timeout: float = MAINTENANCE_TIMEOUT
) -> dict[str, float | None]:
    """What the PBS itself measured for this datastore in the last minutes (its load graph, one point per
    minute): {"read": bytes/s read from the datastore's disk, "write"}. None where the PBS records none: a
    datastore on a network share has no disk of its own to measure (seen live; the PBS's network graph is no
    stand-in, it sums every task on the PBS). One call, no retries; a failure leaves the values None."""
    out: dict[str, float | None] = {"read": None, "write": None}
    try:
        rows = _pbs_get_payload(
            conn,
            f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/rrd",
            query={"cf": "AVERAGE", "timeframe": "hour"},
            retries=0,
            timeout=timeout,
        ).get("data")
        out["read"], out["write"] = _recent_rate(rows, "read_bytes"), _recent_rate(rows, "write_bytes")
    except Exception as exc:
        logger.debug("Load graph of datastore %s unavailable: %s", store, exc)
    return out


def verify_volumes(texts: list[str]) -> dict[str, Any]:
    """The snapshot a verify log is at and its archives so far, from the log's end:
    {"snapshot": "vm/100/2026-…Z", "snapshot_time" (epoch), "volumes": [{"name", "started", and once it is
    through "ended", "read_bytes" (as stored), "bytes" (the archive's size), "seconds", "read_rate", "rate"
    (bytes/s), "errors"}]}. The last volume without "ended" is the one being read. Blobs (the guest's
    configuration) are checked in no time and left out. Empty when the log shows no snapshot."""
    at = next((i for i in range(len(texts) - 1, -1, -1) if _VERIFY_SNAP_RE.search(texts[i])), None)
    if at is None:
        return {}
    head = _VERIFY_SNAP_RE.search(texts[at])
    try:
        when = int(datetime.fromisoformat(head.group(2).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return {}
    volumes: list[dict[str, Any]] = []
    for text in texts[at + 1 :]:
        check = _VERIFY_CHECK_RE.search(text)
        if check:
            if not check.group(1).endswith(".blob"):
                volumes.append({"name": check.group(1), "started": _log_time(text)})
            continue
        done = _VERIFY_DONE_RE.search(text)
        if done and volumes and "ended" not in volumes[-1]:
            volumes[-1] |= {
                "ended": _log_time(text),
                "read_bytes": int(float(done.group(1)) * _MIB),
                "bytes": int(float(done.group(2)) * _MIB),
                "seconds": float(done.group(3)),
                "read_rate": float(done.group(4)) * _MIB,
                "rate": float(done.group(5)) * _MIB,
                "errors": int(done.group(6)),
            }
    out: dict[str, Any] = {"snapshot": head.group(1), "snapshot_time": when, "volumes": volumes}
    # A group's verify: the snapshots this log's end shows as through, oldest first, each with what the PBS
    # read for it. It reads a chunk once per task, so a later snapshot costs only what is new in it.
    history: list[dict[str, Any]] = []
    for text in texts[:at]:
        earlier_head = _VERIFY_SNAP_RE.search(text)
        if earlier_head:
            try:
                taken = int(datetime.fromisoformat(earlier_head.group(2).replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
            history.append({"snapshot_time": taken, "read_bytes": 0, "bytes": 0, "seconds": 0.0, "errors": 0})
            continue
        through = _VERIFY_DONE_RE.search(text)
        if through and history:
            history[-1]["read_bytes"] += int(float(through.group(1)) * _MIB)
            history[-1]["bytes"] += int(float(through.group(2)) * _MIB)
            history[-1]["seconds"] += float(through.group(3))
            history[-1]["errors"] += int(through.group(6))
    if history:
        out["history"] = history
    # A verify of a group reads one snapshot after the other: the pace of the last volume of an earlier one
    # is the task's own measured pace while the current snapshot's first volume is still being read.
    for text in reversed(texts[:at]):
        earlier = _VERIFY_DONE_RE.search(text)
        if earlier:
            out |= {"prior_read_rate": float(earlier.group(4)) * _MIB, "prior_rate": float(earlier.group(5)) * _MIB}
            break
    return out


def verify_data(texts: list[str]) -> dict[str, int]:
    """{archive: bytes the PBS decoded for it} of the FIRST snapshot a verify's log shows. A task reads a chunk
    once, and nothing is read before its first snapshot: that one is read whole, so the figure is the data the
    archive really holds (one chunk of zeros for all the empty space) - far less than its size where a disk
    is thinly used. Only archives that are through; blobs are left out. Empty when the log shows none."""
    out: dict[str, int] = {}
    name: str | None = None
    seen = False
    for text in texts:
        if _VERIFY_SNAP_RE.search(text):
            if seen:
                break
            seen = True
            continue
        if not seen:
            continue
        check = _VERIFY_CHECK_RE.search(text)
        if check:
            name = None if check.group(1).endswith(".blob") else check.group(1)
            continue
        done = _VERIFY_DONE_RE.search(text)
        if done and name:
            out[name] = int(float(done.group(2)) * _MIB)
            name = None
    return out


def verify_result(texts: list[str]) -> dict[str, Any]:
    """What a whole verify log says the task read, for the tooltip of an ended verify: the first snapshot volume
    by volume (that one is read whole: {"name", "bytes" (decoded), "read_bytes" (as stored), "seconds", "rate",
    "read_rate", "errors"}, blobs left out) with its "snapshot_time" (epoch), and the snapshots after it
    together ("more": {"count", "read_bytes", "seconds", "errors"} - of those only what is new is read). Empty
    when the log shows no snapshot."""
    first: dict[str, Any] | None = None
    more = {"count": 0, "read_bytes": 0, "seconds": 0.0, "errors": 0}
    name: str | None = None
    for text in texts:
        head = _VERIFY_SNAP_RE.search(text)
        if head:
            name = None
            if first is None:
                try:
                    when = int(datetime.fromisoformat(head.group(2).replace("Z", "+00:00")).timestamp())
                except ValueError:
                    return {}
                first = {"snapshot_time": when, "volumes": []}
            else:
                more["count"] += 1
            continue
        if first is None:
            continue
        check = _VERIFY_CHECK_RE.search(text)
        if check:
            name = None if check.group(1).endswith(".blob") else check.group(1)
            continue
        done = _VERIFY_DONE_RE.search(text)
        if not done:
            continue
        if more["count"]:
            more["read_bytes"] += int(float(done.group(1)) * _MIB)
            more["seconds"] += float(done.group(3))
            more["errors"] += int(done.group(6))
        elif name:
            first["volumes"].append(
                {
                    "name": name,
                    "read_bytes": int(float(done.group(1)) * _MIB),
                    "bytes": int(float(done.group(2)) * _MIB),
                    "seconds": float(done.group(3)),
                    "read_rate": float(done.group(4)) * _MIB,
                    "rate": float(done.group(5)) * _MIB,
                    "errors": int(done.group(6)),
                }
            )
        name = None
    if first is None:
        return {}
    return first | ({"more": more} if more["count"] else {})


_GC_PHASE_RE = re.compile(r"Start GC phase(\d)")
_GC_MARKED_RE = re.compile(r"marked (\d+)% \((\d+) of (\d+) index files\)")
_GC_PROCESSED_RE = re.compile(r"processed (\d+)% \((\d+) chunks\)")
# A task log line as the API hands it out: "2026-12-05T15:51:17+01:00: Start GC phase2 ...".
_LOG_TIME_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:[+-]\d\d:\d\d|Z)): ")
# A whole GC log's last part: 100 lines of each phase, the phase lines and the summary.
_GC_LOG_TAIL = 260


def _log_time(text: str) -> datetime | None:
    """When PBS wrote this log line, or None where the line carries no time."""
    match = _LOG_TIME_RE.match(text)
    if not match:
        return None
    try:
        return datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_running_maintenance(conn: dict[str, Any]) -> list[dict[str, Any]]:
    """Garbage collections and verifications running on this PBS right now:
    {"upid", "kind" ("gc"/"verify"), "worker_type", "worker_id", "store",
    "target", "started"}.

    The task's id starts with its datastore: "store" (GC, whole-store
    verify), "store:job" (verification job), "store:ns/type/id[/time]"
    (a single namespace, group or snapshot). Tasks of other users are listed
    with Sys.Audit on /system/tasks, which the Audit role has.
    """
    payload = _pbs_get_payload(
        conn,
        "/api2/json/nodes/localhost/tasks",
        query={"running": "1", "limit": "0"},
        retries=0,
        timeout=MAINTENANCE_TIMEOUT,
    )
    rows = payload.get("data")
    tasks = []
    for row in rows if isinstance(rows, list) else []:
        kind = MAINTENANCE_TYPES.get(str(row.get("worker_type") or ""))
        upid = str(row.get("upid") or "")
        if not kind or not upid or row.get("endtime"):
            continue
        worker_id = str(row.get("worker_id") or "")
        store, _, target = worker_id.partition(":")
        tasks.append(
            {
                "upid": upid,
                "kind": kind,
                "worker_type": str(row["worker_type"]),
                "worker_id": worker_id,
                "store": store,
                "target": target.strip("/"),
                "started": _timestamp(row.get("starttime")) or _upid_start(upid),
            }
        )
    return sorted(tasks, key=lambda task: (task["store"], task["kind"], str(task["started"])))


def maintenance_progress(conn: dict[str, Any], upid: str, kind: str) -> dict[str, Any]:
    """How far a running verification or garbage collection is, from the end
    of its task log. Only what PBS itself logs:

    verify: {"percent", "done", "total", "unit" ("groups"/"snapshots"), "group"}
            from "percentage done: 42.00% (5/12 groups)" – a share of the
            groups, not of the data – and the last "verify group store:vm/104";
            plus the snapshot it is at and that one's archives (`verify_volumes`).
    gc:     {"phase", "percent", "done", "total"} from "marked 18% (2160 of
            12000 index files)" in phase 1, {"phase", "percent", "chunks"}
            from "processed 40% (1200000 chunks)" while sweeping. Each phase
            counts from 0 to 100 on its own. With the times of the log lines:
            "phase_started" (the phase's "Start GC phaseN" line) and "at" (the
            line of the percentage) - the phase's pace so far.
    Plus "finished". Keys PBS has not logged yet are missing.
    """
    texts, finished = _task_log_tail(conn, upid, _SYNC_LOG_TAIL, timeout=MAINTENANCE_TIMEOUT)
    state: dict[str, Any] = {"finished": finished}
    if kind == "verify":
        for text in reversed(texts):
            match = _VERIFY_PERCENT_RE.search(text)
            if match:
                state |= {
                    "percent": float(match.group(1)),
                    "done": int(match.group(2)),
                    "total": int(match.group(3)),
                    "unit": match.group(4),
                }
                break
        for text in reversed(texts):
            match = _VERIFY_GROUP_RE.search(text)
            if match:
                state["group"] = match.group(1)
                break
        # A verify of ONE group says how many snapshots it has in its first line - long before its first
        # "percentage done", which comes only when the first snapshot (read whole) is through.
        counts = {m.groups() for m in map(_VERIFY_GROUP_COUNT_RE.search, texts) if m}
        if len(counts) == 1:
            state["group_total"] = int(next(iter(counts))[1])
        return state | verify_volumes(texts)
    for text in reversed(texts):
        phase = _GC_PHASE_RE.search(text)
        if phase:  # a phase that has not logged a percentage yet
            state.setdefault("phase", int(phase.group(1)))
            if (began := _log_time(text)) is not None and state["phase"] == int(phase.group(1)):
                state["phase_started"] = began
            break
        marked = _GC_MARKED_RE.search(text)
        if marked and "percent" not in state:
            state |= {
                "phase": 1,
                "percent": float(marked.group(1)),
                "done": int(marked.group(2)),
                "total": int(marked.group(3)),
                "at": _log_time(text),
            }
            continue  # further up: the line that started the phase
        processed = _GC_PROCESSED_RE.search(text)
        if processed and "percent" not in state:
            # Sweeping: phase 2, or phase 3 on an S3 datastore – the phase
            # line further up says which.
            state |= {"percent": float(processed.group(1)), "chunks": int(processed.group(2)), "at": _log_time(text)}
    if "percent" in state:
        state.setdefault("phase", 2)
    if state.get("at") is None:
        state.pop("at", None)
    return state


def gc_sweep_seconds(conn: dict[str, Any], upid: str) -> int | None:
    """How long a finished garbage collection swept (from "Start GC phase2" to its last log line), or None.
    What a running GC still has ahead of it after marking."""
    texts, _finished = _task_log_tail(conn, upid, _GC_LOG_TAIL, timeout=MAINTENANCE_TIMEOUT)
    began = next((_log_time(x) for x in texts if (m := _GC_PHASE_RE.search(x)) and m.group(1) == "2"), None)
    ended = next((when for x in reversed(texts) if (when := _log_time(x)) is not None), None)
    if began is None or ended is None or ended < began:
        return None
    return int((ended - began).total_seconds())


_GC_REMOVED_RE = re.compile(r"Removed garbage: ([\d.]+) (B|KiB|MiB|GiB|TiB|PiB)\b")
_GC_PENDING_RE = re.compile(r"Pending removals: ([\d.]+) (B|KiB|MiB|GiB|TiB|PiB)\b")
_GC_RESULT_TAIL = 60  # the summary is the end of the log


def gc_log_result(texts: Iterable[str]) -> tuple[int, int] | None:
    """(bytes removed, bytes pending) as a finished GC's log sums them up ("Removed garbage: 12.5 GiB",
    "Pending removals: 3.1 GiB (in 2000 chunks)"), in the precision the log has; None when it names no removal.
    PBS logs the pending line only when something is pending: without it nothing is."""
    removed = pending = None
    for text in texts:
        if m := _GC_REMOVED_RE.search(text):
            removed = int(float(m.group(1)) * _BINARY[m.group(2)])
        elif m := _GC_PENDING_RE.search(text):
            pending = int(float(m.group(1)) * _BINARY[m.group(2)])
    return None if removed is None else (removed, pending or 0)


def fetch_gc_result(
    conn: dict[str, Any], store: str, upid: str, timeout: float = MAINTENANCE_TIMEOUT
) -> tuple[int, int] | None:
    """(bytes removed, bytes pending) of the ended GC `upid`: PBS's exact counts when the datastore's GC status
    is still that run's (`GET /admin/datastore/{store}/gc`), else what the task's log says; None when neither
    tells. Read-only, no retries; a failed read raises."""
    data = _pbs_get_payload(
        conn, f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/gc", retries=0, timeout=timeout
    ).get("data")
    if isinstance(data, dict) and data.get("upid") == upid:
        try:
            return max(0, int(data["removed-bytes"])), max(0, int(data.get("pending-bytes") or 0))
        except KeyError, TypeError, ValueError:
            pass
    texts, _finished = _task_log_tail(conn, upid, _GC_RESULT_TAIL, timeout=timeout)
    return gc_log_result(texts)


def last_run_seconds(conn: dict[str, Any], worker_type: str, worker_id: str) -> int | None:
    """How long the last finished run of this task took (same type and id:
    the same datastore's GC, the same verification job), or None."""
    return (last_run(conn, worker_type, worker_id) or {}).get("seconds")


def last_run(conn: dict[str, Any], worker_type: str, worker_id: str) -> dict[str, Any] | None:
    """{"seconds", "upid"} of the last finished run of this task, or None."""
    store = worker_id.partition(":")[0]
    payload = _pbs_get_payload(
        conn,
        "/api2/json/nodes/localhost/tasks",
        query={"typefilter": worker_type, "store": store, "limit": "50"},
        retries=0,
        timeout=MAINTENANCE_TIMEOUT,
    )
    rows = payload.get("data")
    for row in rows if isinstance(rows, list) else []:  # newest first
        status = str(row.get("status") or "")
        if (
            row.get("worker_type") == worker_type
            and str(row.get("worker_id") or "") == worker_id
            and row.get("endtime")
            and (status == "OK" or status.startswith("WARNINGS"))
        ):
            try:
                seconds = max(0, int(row["endtime"]) - int(row["starttime"]))
            except KeyError, TypeError, ValueError:
                return None
            return {"seconds": seconds, "upid": str(row.get("upid") or "")}
    return None


def fetch_pbs_sync_jobs(conn: dict[str, Any], retries: int = 2) -> list[dict[str, Any]]:
    """Sync jobs on this PBS (pull, push and local), with the remote resolved
    to its host and fingerprint so it can be matched to a registered PBS.
    `retries=0` for the frequent live check (it is asked again soon)."""
    base_url = conn["api_url"].rstrip("/")
    token_id = conn["api_token_id"]
    token_secret = conn["api_token_secret"]
    path = "/api2/json/admin/sync"
    try:
        # Push jobs (PBS 3.3+) are only listed on request.
        jobs = _pbs_get_json(base_url, path, token_id, token_secret, query={"sync-direction": "all"}, retries=retries)
    except PBSSyncError as exc:
        if "HTTP 400" not in str(exc):
            raise
        jobs = _pbs_get_json(base_url, path, token_id, token_secret, retries=retries)
    remotes = {
        str(r.get("name")): r
        for r in _pbs_get_json(base_url, "/api2/json/config/remote", token_id, token_secret, retries=retries)
    }
    result: list[dict[str, Any]] = []
    for job in jobs:
        if not job.get("id") or not job.get("store"):
            continue
        remote_name = str(job.get("remote") or "")
        remote = remotes.get(remote_name, {})
        result.append(
            {
                "job_id": str(job["id"]),
                "direction": "push" if job.get("sync-direction") == "push" else "pull",
                "store": str(job["store"]),
                "ns": str(job.get("ns") or ""),
                "remote_name": remote_name,
                "remote_host": str(remote.get("host") or ""),
                "remote_fingerprint": str(remote.get("fingerprint") or ""),
                "remote_store": str(job.get("remote-store") or ""),
                "remote_ns": str(job.get("remote-ns") or ""),
                "schedule": str(job.get("schedule") or ""),
                "last_run_state": str(job.get("last-run-state") or ""),
                "last_run_at": _timestamp(job.get("last-run-endtime")),
                # While a job runs PBS reports only its task UPID, no end or state.
                "running_since": None if job.get("last-run-endtime") else _upid_start(job.get("last-run-upid")),
                "running_upid": None,
                "next_run_at": _timestamp(job.get("next-run")),
                "own": _own_sync_job(job),  # id prefix AND comment mark (the status list carries the comment)
            }
        )
    # Progress is fetched live by the cluster page, never stored.
    for job, raw in zip(result, [j for j in jobs if j.get("id") and j.get("store")], strict=True):
        if job["running_since"]:
            job["running_upid"] = str(raw.get("last-run-upid"))
    return result


def fetch_pbs_cert_fingerprints(conn: dict[str, Any], timeout: float = 10.0) -> list[str]:
    """Fingerprint of the certificate this PBS serves, to recognise it when
    PVE or another PBS knows it under a different name or address.

    Read from the TLS handshake: PBS's certificates API needs Sys.Modify,
    which a read-only token does not have.
    """
    parts = parse.urlsplit(conn["api_url"])
    pem = ssl.get_server_certificate((parts.hostname or "", parts.port or 8007), timeout=timeout)
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).digest()
    return [":".join(f"{b:02X}" for b in digest)]


def fetch_datastore_usage(conn: dict[str, Any]) -> list[dict[str, Any]]:
    """Capacity of every datastore on this PBS, incl. PBS's own full-date estimate.

    Datastores reporting an error (e.g. not mounted) are skipped.
    """
    rows = _pbs_get_json(
        conn["api_url"].rstrip("/"),
        "/api2/json/status/datastore-usage",
        conn["api_token_id"],
        conn["api_token_secret"],
    )
    now = datetime.now(UTC)
    result: list[dict[str, Any]] = []
    for row in rows:
        if row.get("error") or not row.get("store") or row.get("total") is None:
            continue
        estimate = row.get("estimated-full-date")
        try:
            full_at = datetime.fromtimestamp(int(estimate), UTC) if estimate and int(estimate) > 0 else None
        except TypeError, ValueError, OSError:
            full_at = None
        # PBS extrapolates the last month linearly; shrinking usage (prune/GC)
        # puts the 100 % crossing in the past, meaning it is not filling up.
        if full_at is not None and full_at <= now:
            full_at = None
        result.append(
            {
                "store": str(row["store"]),
                "total_bytes": int(row.get("total") or 0),
                "used_bytes": int(row.get("used") or 0),
                "avail_bytes": int(row.get("avail") or 0),
                "estimated_full_at": full_at,
                **usage_history(row),
            }
        )
    return result


# The month's usage as PBS keeps it, thinned to this many points for the small chart of the diagram.
HISTORY_POINTS = 60


def usage_history(row: Mapping[str, Any]) -> dict[str, Any]:
    """The usage of the last month from a `status/datastore-usage` row: PBS's own series its full-date estimate
    is drawn from (`history`: used/total per step, None where it has no value; `history-start`, `history-delta`
    in seconds). Thinned to HISTORY_POINTS, each point in permille. All None when PBS sent no usable series."""
    empty = {"history": None, "history_start": None, "history_delta": None}
    values = row.get("history")
    try:
        start, delta = int(row.get("history-start") or 0), int(row.get("history-delta") or 0)
    except TypeError, ValueError:
        return empty
    if not isinstance(values, list) or start <= 0 or delta <= 0:
        return empty
    step = max(1, -(-len(values) // HISTORY_POINTS))
    points: list[int | None] = []
    for value in values[::step]:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value == value
        points.append(round(min(1.0, max(0.0, float(value))) * 1000) if ok else None)
    if sum(p is not None for p in points) < 2:
        return empty
    try:
        began = datetime.fromtimestamp(start, UTC)
    except OverflowError, OSError, ValueError:
        return empty
    return {"history": points, "history_start": began, "history_delta": delta * step}


# PBS extrapolates the last month linearly: on a datastore still mostly empty
# a first burst of backups reads as "full soon". Below this share in use its
# estimate is no reason for a warning.
FULL_ESTIMATE_FROM_PCT = 50


def assess_datastore_usage(
    used_bytes: int, total_bytes: int, estimated_full_at: datetime | None, now: datetime | None = None
) -> str:
    """ok / warning (≥ 80 % or full within 60 days) / critical (≥ 90 % or within 14 days).
    Below FULL_ESTIMATE_FROM_PCT in use the estimate does not count."""
    if total_bytes <= 0:
        return "ok"
    pct = used_bytes / total_bytes * 100
    days_left = None
    if estimated_full_at is not None and pct >= FULL_ESTIMATE_FROM_PCT:
        days_left = (estimated_full_at - (now or datetime.now(UTC))).total_seconds() / 86400
        if days_left < 0:  # a past estimate means shrinking usage, see fetch_datastore_usage
            days_left = None
    if pct >= 90 or (days_left is not None and days_left <= 14):
        return "critical"
    if pct >= 80 or (days_left is not None and days_left <= 60):
        return "warning"
    return "ok"


# (kind, config endpoint) of the jobs PBS runs on a schedule. Garbage
# collection has no job of its own: it is a schedule on the datastore.
_JOB_CONFIGS = (
    ("prune", "/api2/json/config/prune"),
    ("verify", "/api2/json/config/verify"),
    ("sync", "/api2/json/config/sync"),
    ("gc", "/api2/json/config/datastore"),
)


def _own_sync_job(row: Mapping[str, Any]) -> bool:
    """A sync job of Backup Sentinel's own (stage 4): id `bs-pull-…` / `bs-esync-…` AND a comment with the mark."""
    from app.services.conductor.settings import MARK

    return str(row.get("id") or "").startswith(("bs-pull-", "bs-esync-")) and str(row.get("comment") or "").startswith(
        MARK
    )


def fetch_pbs_job_configs(conn: dict[str, Any], failed: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Scheduled jobs on this PBS: prune, verify and sync jobs, and one
    pseudo-job ("gc:<store>") per datastore with a gc-schedule. Each is
    {"kind", "job_id", "store", "ns", "schedule", "enabled", "comment", "raw"}.

    An endpoint that cannot be read (missing rights, an old PBS) does not
    stop the others; its kind and the error go into `failed`."""
    base_url = conn["api_url"].rstrip("/")
    jobs: list[dict[str, Any]] = []
    for kind, path in _JOB_CONFIGS:
        try:
            rows = _pbs_get_json(base_url, path, conn["api_token_id"], conn["api_token_secret"], retries=1)
        except PBSSyncError as exc:
            if failed is not None:
                failed[kind] = str(exc)
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            if kind == "gc":
                if not row.get("name") or not row.get("gc-schedule"):
                    continue
                job_id, store, ns = f"gc:{row['name']}", str(row["name"]), ""
                schedule = str(row["gc-schedule"])
            else:
                if not row.get("id"):
                    continue
                if kind == "sync" and _own_sync_job(row):
                    continue  # stage 4: Backup Sentinel's own pull slot / emergency sync jobs are not inventoried
                job_id, store, ns = str(row["id"]), str(row.get("store") or ""), str(row.get("ns") or "")
                schedule = str(row.get("schedule") or "")
            jobs.append(
                {
                    "kind": kind,
                    "job_id": job_id,
                    "store": store,
                    "ns": ns,
                    "schedule": schedule,
                    "enabled": str(row.get("disable", 0)).lower() not in {"1", "true"},
                    "comment": str(row.get("comment") or ""),
                    "raw": row,
                }
            )
    return jobs


# Task types of the history, as PBS names them, and what they work on:
# "group" ones carry "[ns/]type/id[/time]" after the datastore.
TASK_KINDS = {
    "backup": "backup",
    "sync": "sync",
    "syncjob": "sync",
    "prune": "prune",
    "prunejob": "prune",
    **MAINTENANCE_TYPES,
}
_GROUP_TASKS = {"backup", "prune", "verify_group", "verify_snapshot"}
_GROUP_TYPES = {"vm", "ct", "host"}
TASK_PAGE = 500


def _task_target(worker_type: str, worker_id: str) -> tuple[str, str, str]:
    """(store, namespace, group) from a task's worker id: "store",
    "store:vm/100", "store:ns1/ns2/ct/7[/time]"; a group prune writes
    "store:ns:type/id" ("nas-a::vm/100" in the root namespace). A prune JOB
    ("prunejob") names no group: it is the datastore's."""
    if worker_type == "sync":
        return worker_id, "", ""  # a one-off pull: the local datastore only
    if worker_type == "syncjob":
        # "remote:remote_store:store:ns:job_id" ("-" as remote for a local sync)
        parts = worker_id.split(":")
        return (parts[2], parts[3], "") if len(parts) == 5 and parts[2] else ("", "", "")
    store, _, rest = worker_id.partition(":")
    if worker_type not in _GROUP_TASKS:
        return store, "", ""
    if worker_type == "prune" and ":" in rest:
        ns, _, group = rest.partition(":")
        kind, _, backup_id = group.partition("/")
        if kind in _GROUP_TYPES and backup_id and "/" not in backup_id:
            return store, ns.strip("/"), group
        return store, "", ""
    parts = [p for p in rest.split("/") if p]
    for i in range(len(parts) - 2, -1, -1):
        if parts[i] in _GROUP_TYPES:
            return store, "/".join(parts[:i]), f"{parts[i]}/{parts[i + 1]}"
    return store, "", ""


def _sync_job_id(worker_type: str, worker_id: str) -> str:
    """The job id of a sync JOB run (`syncjob`: the last part of `remote:remote-store:store:ns:job-id`), else ""."""
    if worker_type != "syncjob":
        return ""
    parts = worker_id.split(":")
    return parts[4] if len(parts) == 5 else ""


def fetch_pbs_task_history(conn: dict[str, Any], since: datetime) -> list[dict[str, Any]]:
    """Finished and running tasks since `since` (paged): {"upid", "kind"
    (backup/sync/verify/gc/prune), "store", "ns", "group" ("vm/100" or ""),
    "started", "ended" (None while running), "ok" (None while running), "user"}.
    Tasks of other kinds (logins, log rotation …) are left out."""
    tasks: list[dict[str, Any]] = []
    start = 0
    while True:
        payload = _pbs_get_payload(
            conn,
            "/api2/json/nodes/localhost/tasks",
            query={"since": str(int(since.timestamp())), "limit": str(TASK_PAGE), "start": str(start)},
            retries=1,
        )
        rows = payload.get("data")
        rows = rows if isinstance(rows, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            worker_type = str(row.get("worker_type") or "")
            kind = TASK_KINDS.get(worker_type)
            upid = str(row.get("upid") or "")
            started = _timestamp(row.get("starttime")) or _upid_start(upid)
            if not kind or not upid or not started:
                continue
            store, ns, group = _task_target(worker_type, str(row.get("worker_id") or ""))
            ended = _timestamp(row.get("endtime"))
            status = str(row.get("status") or "")
            tasks.append(
                {
                    "upid": upid,
                    "kind": kind,
                    "store": store,
                    "ns": ns,
                    "group": group,
                    "started": started,
                    "ended": ended,
                    "ok": (status == "OK" or status.startswith("WARNINGS")) if ended else None,
                    "user": str(row.get("user") or ""),
                    "job_id": _sync_job_id(worker_type, str(row.get("worker_id") or "")),
                }
            )
        if len(rows) < TASK_PAGE:
            return tasks
        start += len(rows)


# What runs on a PBS for the conductor's observer (app.services.conductor.observer).
RUNNING_KINDS = {**TASK_KINDS, "reader": "restore"}


def fetch_running_tasks(conn: dict[str, Any], timeout: float = MAINTENANCE_TIMEOUT) -> list[dict[str, Any]]:
    """Every task running on this PBS now that occupies a datastore: {"upid",
    "kind" (backup/sync/verify/gc/prune/restore), "store", "ns", "group"
    ("vm/100" or ""), "started", "remote", "remote_store"} — the last two for a
    sync job ("" otherwise). One call, no retries (the next cycle asks again).
    Other users' tasks are listed only with Sys.Audit on /system/tasks
    (`may_list_all_tasks`)."""
    payload = _pbs_get_payload(
        conn, "/api2/json/nodes/localhost/tasks", query={"running": "1", "limit": "0"}, retries=0, timeout=timeout
    )
    rows = payload.get("data")
    tasks = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("endtime"):
            continue
        worker_type = str(row.get("worker_type") or "")
        kind = RUNNING_KINDS.get(worker_type)
        upid = str(row.get("upid") or "")
        started = _timestamp(row.get("starttime")) or _upid_start(upid)
        if not kind or not upid or not started:
            continue
        worker_id = str(row.get("worker_id") or "")
        if worker_type == "reader":  # "store:[ns/]type/id[/time]", like a group task
            store, ns, group = _task_target("backup", worker_id)
        else:
            store, ns, group = _task_target(worker_type, worker_id)
        remote = remote_store = ""
        if worker_type == "syncjob":
            parts = worker_id.split(":")
            if len(parts) == 5:
                remote, remote_store = ("" if parts[0] == "-" else parts[0]), parts[1]
        tasks.append(
            {
                "upid": upid,
                "kind": kind,
                "store": store,
                "ns": ns,
                "group": group,
                "started": started,
                "remote": remote,
                "remote_store": remote_store,
                "job_id": _sync_job_id(worker_type, worker_id),
                "user": str(row.get("user") or ""),
            }
        )
    return tasks


def may_list_all_tasks(conn: dict[str, Any], timeout: float = MAINTENANCE_TIMEOUT) -> bool:
    """Whether the token sees every user's tasks (Sys.Audit on /system/tasks);
    without it PBS lists only the token's own tasks, so "nothing running"
    would be a guess."""
    payload = _pbs_get_payload(
        conn, "/api2/json/access/permissions", query={"path": "/system/tasks"}, retries=0, timeout=timeout
    )
    data = payload.get("data")
    privileges = data.get("/system/tasks") if isinstance(data, dict) else None
    # The value is the propagate bit, not a grant flag: a privilege that is listed is granted.
    return isinstance(privileges, dict) and "Sys.Audit" in privileges


def fetch_pbs_timezone(conn: dict[str, Any], timeout: float = MAINTENANCE_TIMEOUT) -> str | None:
    """The PBS's own timezone (`GET /nodes/localhost/time` -> `timezone`, e.g. "Europe/Berlin"); the zone its
    calendar events are read in. None when the answer names none. One call, no retries."""
    data = _pbs_get_payload(conn, "/api2/json/nodes/localhost/time", retries=0, timeout=timeout).get("data")
    zone = data.get("timezone") if isinstance(data, dict) else None
    # seen live: the zone comes with a trailing newline ("Europe/Berlin\n")
    return zone.strip() if isinstance(zone, str) and zone.strip() else None


def fetch_datastore_maintenance(conn: dict[str, Any], timeout: float = MAINTENANCE_TIMEOUT) -> dict[str, str]:
    """Datastores of this PBS in a maintenance mode: name -> `maintenance-mode` as
    configured ("offline", "read-only,message=..."). From the datastore
    configuration, which an `offline` store still serves. One call, no retries."""
    payload = _pbs_get_payload(conn, "/api2/json/config/datastore", retries=0, timeout=timeout)
    rows = payload.get("data")
    return {
        str(row["name"]): str(row["maintenance-mode"])
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and row.get("name") and row.get("maintenance-mode")
    }


def fetch_gc_status(conn: dict[str, Any], store: str, timeout: float = MAINTENANCE_TIMEOUT) -> datetime | None:
    """When the datastore's last garbage collection ended, if it succeeded
    (`GET /admin/datastore/{store}/gc`); None when it never ran, failed or the
    answer does not say. One call, no retries."""
    payload = _pbs_get_payload(
        conn, f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/gc", retries=0, timeout=timeout
    )
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    state = str(data.get("last-run-state") or "")
    if state.upper() != "OK" and not state.upper().startswith("WARNINGS"):
        return None
    return _timestamp(data.get("last-run-endtime"))


def fetch_task_status(conn: dict[str, Any], upid: str, timeout: float = MAINTENANCE_TIMEOUT) -> dict[str, Any]:
    """The state of one task (`GET /nodes/localhost/tasks/{upid}/status`): {"running" (bool),
    "exitstatus" (PBS's text, e.g. "OK"; None while running), "ended" (datetime or None)}.
    One call, no retries; a failure is a PBSSyncError with the HTTP status."""
    path = f"/api2/json/nodes/localhost/tasks/{parse.quote(upid, safe='')}/status"
    try:
        payload = api_get_payload(conn["api_url"].rstrip("/"), path, pbs_auth_header(conn), label="PBS",
                                  retries=0, timeout=timeout)  # fmt: skip
    except APIError as exc:
        failure = PBSSyncError(str(exc))
        failure.status = exc.status
        raise failure from exc
    data = payload.get("data")
    if not isinstance(data, dict):
        raise PBSSyncError(f"PBS answered the status of {upid} with something that is no status")
    running = str(data.get("status") or "") == "running"
    exitstatus = None if running else str(data.get("exitstatus") or "") or None
    return {"running": running, "exitstatus": exitstatus, "ended": None if running else _timestamp(data.get("endtime"))}


def fetch_snapshot_protected(
    conn: dict[str, Any], store: str, ns: str, group: str, snapshot: datetime, timeout: float = MAINTENANCE_TIMEOUT
) -> bool:
    """Whether one snapshot is protected right now (`GET /admin/datastore/{store}/protected`; the source
    returns the flag although the schema says null). One call, no retries; an answer that is not a bool
    raises PBSSyncError (never taken for "not protected")."""
    backup_type, _, backup_id = group.partition("/")
    query = {"backup-type": backup_type, "backup-id": backup_id, "backup-time": str(int(snapshot.timestamp()))}
    if ns:
        query["ns"] = ns
    payload = _pbs_get_payload(
        conn,
        f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/protected",
        query=query,
        retries=0,
        timeout=timeout,
    )
    value = payload.get("data")
    if not isinstance(value, bool):
        raise PBSSyncError(f"protection of {group}@{query['backup-time']} unreadable: {value!r}")
    return value


def fetch_snapshot_notes(
    conn: dict[str, Any], store: str, ns: str, group: str, snapshot: datetime, timeout: float = MAINTENANCE_TIMEOUT
) -> str:
    """The notes (the comment) of one snapshot right now (`GET /admin/datastore/{store}/notes`), "" when it has
    none. One call, no retries; an answer that is no text raises PBSSyncError (never taken for "no notes")."""
    backup_type, _, backup_id = group.partition("/")
    query = {"backup-type": backup_type, "backup-id": backup_id, "backup-time": str(int(snapshot.timestamp()))}
    if ns:
        query["ns"] = ns
    payload = _pbs_get_payload(
        conn,
        f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/notes",
        query=query,
        retries=0,
        timeout=timeout,
    )
    value = payload.get("data")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PBSSyncError(f"notes of {group}@{query['backup-time']} unreadable: {value!r}")
    return value


def fetch_group_snapshots(
    conn: dict[str, Any], store: str, ns: str, group: str, timeout: float = MAINTENANCE_TIMEOUT
) -> list[dict[str, Any]]:
    """The snapshots of one group as PBS lists them now, with their verification:
    [{"backup_time" (epoch), "verify_state" ("ok"/"failed"/None), "verify_upid"}].
    One call, no retries."""
    backup_type, _, backup_id = group.partition("/")
    query = {"backup-type": backup_type, "backup-id": backup_id}
    if ns:
        query["ns"] = ns
    payload = _pbs_get_payload(
        conn,
        f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/snapshots",
        query=query,
        retries=0,
        timeout=timeout,
    )
    rows = payload.get("data")
    out = []
    for snap in rows if isinstance(rows, list) else []:
        if not isinstance(snap, dict) or snap.get("backup-time") is None:
            continue
        if (str(snap.get("backup-type") or ""), str(snap.get("backup-id") or "")) != (backup_type, backup_id):
            continue
        verification = snap.get("verification") if isinstance(snap.get("verification"), dict) else {}
        out.append(
            {
                "backup_time": int(snap["backup-time"]),
                "verify_state": str(verification.get("state") or "") or None,
                "verify_upid": str(verification.get("upid") or "") or None,
                "archive_sizes": {
                    str(f["filename"]): int(f.get("size") or 0)
                    for f in snap.get("files") or []
                    if isinstance(f, dict) and str(f.get("filename") or "").endswith((".fidx", ".didx"))
                },
            }
        )
    return out


def fetch_group_owner(
    conn: dict[str, Any], store: str, ns: str, group: str, timeout: float = MAINTENANCE_TIMEOUT
) -> str | None:
    """The owner of one backup group right now (`GET /admin/datastore/{store}/groups`, its `owner`); None when
    the namespace holds no such group. One call, no retries; an answer without an owner for the group raises
    PBSSyncError (never taken for "no such group"). Owners are mixed within one namespace (seen live), so a
    pull is prepared with exactly this group's owner."""
    backup_type, _, backup_id = group.partition("/")
    query = {"ns": ns} if ns else {}
    try:
        payload = _pbs_get_payload(
            conn,
            f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/groups",
            query=query,
            retries=0,
            timeout=timeout,
        )
    except PBSSyncError as exc:
        # the offsite namespace does not exist yet: the group is new (PBS creates the namespace on the pull)
        text = str(exc).lower()
        if ns and exc.status == 400 and "namespace" in text and ("not exist" in text or "not found" in text):
            return None
        raise
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise PBSSyncError(f"groups of {store}/{ns} unreadable")
    for row in rows:
        if not isinstance(row, dict):
            continue
        if (str(row.get("backup-type") or ""), str(row.get("backup-id") or "")) != (backup_type, backup_id):
            continue
        owner = row.get("owner")
        if not isinstance(owner, str) or not owner.strip():
            raise PBSSyncError(f"owner of {store}/{ns}/{group} unreadable")
        return owner.strip()
    return None


def fetch_sync_job_configs(conn: dict[str, Any], timeout: float = MAINTENANCE_TIMEOUT) -> list[dict[str, Any]]:
    """Every sync job's configuration as PBS stores it, pull and push (`GET /config/sync?sync-direction=all`: `id`, `store`, `ns`, `remote`,
    `remote-store`, `remote-ns`, `owner`, `schedule`, `group-filter` (a list), `comment`, …). One call, no
    retries (stage 4: whether a pull slot job exists, the takeover's preview and the drift guard)."""
    try:  # PBS lists only pull jobs without `sync-direction`; push jobs (PBS 3.3+) only on request
        payload = _pbs_get_payload(conn, "/api2/json/config/sync", query={"sync-direction": "all"}, retries=0,
                                   timeout=timeout)  # fmt: skip
    except PBSSyncError as exc:
        if exc.status != 400:  # an older PBS without the parameter: pull jobs are all it has
            raise
        payload = _pbs_get_payload(conn, "/api2/json/config/sync", retries=0, timeout=timeout)
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise PBSSyncError("sync job configuration unreadable")
    return [dict(row) for row in rows if isinstance(row, dict) and row.get("id")]
