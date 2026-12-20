"""How much of a disk a restore really has to copy, known before it starts.

Proxmox reports a restore's progress against the full size of each disk. Empty
stretches (chunks of zeroes) are skipped in no time, written data is fetched
and written: a disk a third full crawls to 28 % and then jumps to 98 %, and a
finish time worked out from that percent is far off.

A snapshot's index file (.fidx) lists one digest per 4 MiB chunk in the order
of the disk. Every empty chunk has the same digest, so the index says which
stretches of the disk hold data. From it a profile per disk is kept: its size,
its data bytes and the data bytes up to each of up to 256 marks along the disk.
With the profile the progress counts the data copied so far against all data.

The profile is checked while the restore runs: Proxmox reports the zero bytes
it skipped, and a profile that disagrees is dropped (progress then counts
against the full size again, as it did before).

Cost on the PBS: one listing of the guest's snapshots and one download of each
disk's index (about 800 KB per 100 GB of disk). It needs the right to read the
datastore (role DatastoreReader), as the datastore's space figures do.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib import parse

import numpy as np

from app.services.pbs import PBSSyncError, _pbs_get_bytes, _pbs_get_payload
from app.services.pbs_space import FIDX_MAGIC

logger = logging.getLogger(__name__)

_HEADER = 4096
MARKS = 256
INDEX_TIMEOUT = 60.0
# "…:backup/vm/102/2026-12-20T01:00:05Z"
_SNAPSHOT = re.compile(r"backup/(vm|ct)/([^/]+)/(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z")
_ZERO_DIGESTS: dict[int, int] = {}


def _plain_zero_digest(chunk_size: int) -> int:
    """First 8 bytes (little-endian) of the digest of an empty chunk in a backup that is not encrypted."""
    if chunk_size not in _ZERO_DIGESTS:
        _ZERO_DIGESTS[chunk_size] = int.from_bytes(hashlib.sha256(bytes(chunk_size)).digest()[:8], "little")
    return _ZERO_DIGESTS[chunk_size]


def disk_profile(index: bytes) -> dict[str, Any] | None:
    """The profile of one disk from its .fidx: ``{"size", "data", "marks": [data bytes up to each mark]}``.
    None when the file is no fixed index or does not add up (never a guess from a file not understood).

    The empty chunk: in a plain backup the digest of 4 MiB of zeroes; in an encrypted one that digest is keyed
    and unknown here, so the digest the index repeats most often is taken (``"zero": "most frequent"``) — the
    restore's own zero count confirms or drops it. An index repeating no digest has no empty chunk."""
    if len(index) < _HEADER or index[:8] != FIDX_MAGIC or (len(index) - _HEADER) % 32:
        return None
    size = int.from_bytes(index[64:72], "little")
    chunk = int.from_bytes(index[72:80], "little")
    count = (len(index) - _HEADER) // 32
    if size <= 0 or not 0 < chunk <= 64 * 1024 * 1024 or count != -(-size // chunk):
        return None
    digests = np.frombuffer(index, dtype="<u8", offset=_HEADER)[::4]
    plain = _plain_zero_digest(chunk)
    how = "plain"
    empty = digests == np.uint64(plain)
    if not empty.any():
        values, counts = np.unique(digests, return_counts=True)
        top = int(np.argmax(counts))
        how = "most frequent" if counts[top] >= 2 else "none"
        empty = digests == values[top] if counts[top] >= 2 else np.zeros(count, dtype=bool)
    filled = np.cumsum(~empty)
    marks = min(MARKS, count)
    ends = (np.arange(1, marks + 1) * count + marks - 1) // marks - 1
    return {
        "size": size,
        "data": min(size, int(filled[-1]) * chunk),
        "marks": [min(size, int(n) * chunk) for n in filled[ends]],
        "zero": how,
    }


def data_at(disk: dict[str, Any], position: int) -> float:
    """Data bytes among the first ``position`` bytes of a disk (between two marks: evenly spread)."""
    marks, size = disk.get("marks") or [], int(disk.get("size") or 0)
    if not marks or size <= 0:
        return 0.0
    x = max(0.0, min(1.0, position / size)) * len(marks)
    i = min(int(x), len(marks) - 1)
    below = marks[i - 1] if i else 0
    return below + (marks[i] - below) * min(1.0, x - i)


def data_total(profile: dict[str, Any] | None) -> int:
    return sum(int(d.get("data") or 0) for d in (profile or {}).values())


def work_done(profile: dict[str, Any], finished: set[str], current: str | None, position: int) -> float | None:
    """Share (0–1) of the guest's data restored: the disks done in full plus the data up to the position in the
    current one. None when there is no data to go by."""
    total = data_total(profile)
    if total <= 0:
        return None
    done = sum(int(profile[d].get("data") or 0) for d in finished if d in profile)
    if current in profile and current not in finished:
        done += data_at(profile[current], position)
    return max(0.0, min(1.0, done / total))


def zeroes_agree(disk: dict[str, Any], position: int, zero_bytes: int) -> bool:
    """Whether the zero bytes the restore reports at this position fit the profile (2 % of the disk and two
    chunks of slack: between two marks the profile only knows the mean)."""
    expected = position - data_at(disk, position)
    return abs(expected - zero_bytes) <= 0.02 * int(disk.get("size") or 0) + 8 * 1024 * 1024


def _connection(host: str) -> dict[str, Any] | None:
    from app import db
    from app.services import backup_location as bl

    conn = bl.match_pbs_connection((host or "").strip().lower(), list(db.list_pbs_connections()))
    return dict(conn) if conn is not None else None


def fetch_profile(conn: dict[str, Any], store: str, ns: str, snapshot_id: str) -> dict[str, Any] | None:
    """The profile of a VM snapshot's disks, ``{"scsi0": {...}, …}``, read from the PBS. None for a container
    (no disk image), a snapshot not found, or an index not understood."""
    found = _SNAPSHOT.search(snapshot_id or "")
    if not found or found.group(1) != "vm":
        return None
    backup_time = int(datetime.strptime(found.group(3), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC).timestamp())
    query = {"backup-type": "vm", "backup-id": found.group(2)}
    if ns:
        query["ns"] = ns
    base = f"/api2/json/admin/datastore/{parse.quote(store, safe='')}"
    rows = _pbs_get_payload(conn, f"{base}/snapshots", query=query, retries=0, timeout=INDEX_TIMEOUT).get("data")
    files: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if (
            isinstance(row, dict)
            and row.get("backup-time") == backup_time
            and str(row.get("backup-id")) == query["backup-id"]
        ):
            files = [str(f.get("filename") or "") for f in row.get("files") or [] if isinstance(f, dict)]
    profile: dict[str, Any] = {}
    for name in files:
        if not (name.startswith("drive-") and name.endswith(".img.fidx")):
            continue
        index = _pbs_get_bytes(
            conn,
            f"{base}/download",
            query={**query, "backup-time": str(backup_time), "file-name": name},
            timeout=INDEX_TIMEOUT,
        )
        disk = disk_profile(index)
        if disk is None:
            logger.info("restore estimate: index %s of %s not understood", name, snapshot_id)
            return None
        profile[name.removeprefix("drive-").removesuffix(".img.fidx")] = disk
    return profile or None


def remember(run_id: int, source: dict[str, Any], snapshot_id: str) -> dict[str, Any] | None:
    """Read the profile of the snapshot a run restores and keep it at the run. Never raises: without it the
    progress counts against the full disk size, as before."""
    from app import db_restore

    try:
        conn = _connection(str(source.get("pbs") or ""))
        if conn is None:
            return None
        profile = fetch_profile(
            conn, str(source.get("datastore") or ""), str(source.get("namespace") or ""), snapshot_id
        )
        if profile:
            db_restore.update_run(run_id, data_profile=profile)
        return profile
    except PBSSyncError as exc:
        logger.info("restore estimate: profile of %s not read: %s", snapshot_id, exc)
    except Exception:
        logger.warning("restore estimate: profile of %s failed", snapshot_id, exc_info=True)
    return None
