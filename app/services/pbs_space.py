"""How much room each guest's backups take on a PBS datastore.

PBS has no figure for it: chunks are shared between all backups of a
datastore. What says which chunks a snapshot consists of are its index files
(.fidx for a disk image, .didx for a file archive) — a header and one digest
per chunk. Read once per snapshot, they tell per guest

- how many different chunks its snapshots need (what they take), and
- how many of those no other guest of the datastore uses (what is freed
  when its backups go).

The counts are exact. The size is not: how large a chunk is on disk stands
only at the chunk itself, so a count is multiplied with the mean chunk size
the datastore's last garbage collection found.

Cost on the PBS: one download of each snapshot's index files (about 800 KB
per 100 GB of disk), once. No chunk is opened. It needs the right to read the
datastore (role DatastoreReader); with Audit alone PBS refuses the download.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any
from urllib import parse

import numpy as np

from app import db
from app.services.pbs import PBSSyncError, _pbs_get_bytes, _pbs_get_payload

logger = logging.getLogger(__name__)

Group = tuple[str, str, str, str]  # store, namespace, backup type, backup id

# Index bytes downloaded per PBS and sync: the snapshots of a newly registered
# PBS are worked off over several syncs instead of in one burst.
INDEX_BYTES_PER_SYNC = 1024 * 1024 * 1024

# pbs-datastore/src/file_formats.rs
FIDX_MAGIC = bytes([47, 127, 65, 237, 145, 253, 15, 205])
DIDX_MAGIC = bytes([28, 145, 78, 165, 25, 186, 179, 205])
_HEADER = 4096
_FIXED_CHUNK = 4 * 1024 * 1024

# A chunk is kept as the first 8 bytes of its digest, little-endian: in the
# database (one after the other) and in memory (numpy, so a guest with ten
# million chunks is a matter of a second and some hundred MB, not of minutes
# and gigabytes).
_DIGEST = np.dtype("<u8")


def _digests(values: Iterable[int] | np.ndarray) -> np.ndarray:
    """Digests sorted, each once (a plain sort: faster here than np.unique)."""
    if not isinstance(values, np.ndarray):
        values = np.fromiter(values, dtype=_DIGEST)
    ordered = np.sort(values.astype(_DIGEST, copy=False))
    if len(ordered) < 2:
        return ordered
    first = np.ones(len(ordered), dtype=bool)
    first[1:] = ordered[1:] != ordered[:-1]
    return ordered[first]


def index_digests(data: bytes) -> np.ndarray:
    """The chunks an index file lists, each once and sorted, as the first
    8 bytes of its digest.

    .fidx: 4096 bytes header, then 32 bytes digest per chunk.
    .didx: 4096 bytes header, then per chunk 8 bytes end offset + 32 bytes digest.
    """
    if len(data) < _HEADER:
        raise ValueError("index file shorter than its header")
    length = len(data) - _HEADER
    if data[:8] == FIDX_MAGIC and length % 32 == 0:
        return _digests(np.frombuffer(data, dtype=_DIGEST, offset=_HEADER)[::4])
    if data[:8] == DIDX_MAGIC and length % 40 == 0:
        return _digests(np.frombuffer(data, dtype=_DIGEST, offset=_HEADER)[1::5])
    raise ValueError("not a PBS chunk index")


class GroupChunks:
    """The chunks of one guest: every digest once, and per snapshot a bitmap
    of the ones it uses — so a pruned snapshot can be taken out again.

    A bitmap has one bit per position in `digests`, lowest bit first; one
    written before the guest got more chunks is shorter (the rest is 0)."""

    def __init__(self, digests: bytes = b"", bitmaps: dict[int, bytes] | None = None) -> None:
        self.digests = np.frombuffer(digests, dtype=_DIGEST)
        self.bitmaps = {time: np.frombuffer(raw, dtype=np.uint8) for time, raw in (bitmaps or {}).items()}

    def add(self, backup_time: int, digests: Iterable[int] | np.ndarray) -> None:
        wanted = _digests(digests)
        known = len(self.digests)
        # Which of the guest's chunks the snapshot uses: each looked up in the
        # snapshot's sorted digests (the guest's own are in stored order).
        marks = np.zeros(known, dtype=bool)
        hit = np.zeros(len(wanted), dtype=bool)
        if known and len(wanted):
            at = np.searchsorted(wanted, self.digests)
            np.minimum(at, len(wanted) - 1, out=at)
            marks = wanted[at] == self.digests
            hit[at[marks]] = True
        new = wanted[~hit]  # chunks the guest did not have: appended, all used
        self.digests = np.concatenate([self.digests, new])
        self.bitmaps[backup_time] = np.packbits(
            np.concatenate([marks, np.ones(len(new), dtype=bool)]), bitorder="little"
        )

    def compact(self) -> None:
        """Drop the chunks no snapshot uses any more."""
        length = len(self.digests)
        used = np.zeros((length + 7) // 8, dtype=np.uint8)
        for bitmap in self.bitmaps.values():
            used[: len(bitmap)] |= bitmap
        keep = np.unpackbits(used, bitorder="little", count=length).astype(bool)
        if keep.all():
            return
        self.digests = self.digests[keep]
        for backup_time, bitmap in self.bitmaps.items():
            marks = np.unpackbits(bitmap, bitorder="little", count=length)
            self.bitmaps[backup_time] = np.packbits(marks[keep], bitorder="little")

    def stored(self) -> tuple[bytes, int, dict[int, bytes]]:
        size = (len(self.digests) + 7) // 8
        return (
            self.digests.tobytes(),
            len(self.digests),
            {time: bitmap.tobytes().ljust(size, b"\0") for time, bitmap in self.bitmaps.items()},
        )


def different_chunks(groups: dict[Any, bytes]) -> int:
    """How many different chunks all guests use together, a chunk several
    guests share counted once."""
    parts = [np.frombuffer(raw, dtype=_DIGEST) for raw in groups.values() if raw]
    if not parts:
        return 0
    merged = np.concatenate(parts)
    merged.sort()
    return int(np.count_nonzero(merged[1:] != merged[:-1])) + 1


def canonical_ids(conns: list[dict[str, Any]]) -> dict[int, int]:
    """A PBS registered for several clusters is one PBS: every registration's
    id mapped to the lowest one, under which its snapshots are kept — so its
    index files are read once, not once per cluster."""
    by_url: dict[str, int] = {}
    for conn in sorted(conns, key=lambda c: c["id"]):
        by_url.setdefault(str(conn.get("api_url") or "").rstrip("/").lower(), conn["id"])
    return {conn["id"]: by_url[str(conn.get("api_url") or "").rstrip("/").lower()] for conn in conns}


def _download(conn: dict[str, Any], group: Group, backup_time: int, archive: str) -> bytes:
    store, ns, backup_type, backup_id = group
    query = {"backup-type": backup_type, "backup-id": backup_id, "backup-time": str(backup_time), "file-name": archive}
    if ns:
        query["ns"] = ns
    return _pbs_get_bytes(conn, f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/download", query=query)


def _gc_counts(conn: dict[str, Any], store: str) -> tuple[int | None, int | None]:
    """Bytes and number of the chunks on disk, as the last garbage collection
    counted them (None: never ran, or not readable)."""
    try:
        data = _pbs_get_payload(conn, f"/api2/json/admin/datastore/{parse.quote(store, safe='')}/gc", retries=0).get(
            "data"
        )
    except PBSSyncError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    try:
        disk_bytes, disk_chunks = int(data.get("disk-bytes") or 0), int(data.get("disk-chunks") or 0)
    except (TypeError, ValueError):
        return None, None
    return (disk_bytes, disk_chunks) if disk_bytes > 0 and disk_chunks > 0 else (None, None)


def collect(conn: dict[str, Any], listed: dict[tuple[str, str], list[dict[str, Any]]]) -> int:
    """Remember the snapshots just listed on this PBS (`listed`: per datastore
    and namespace read in full) and read the index files of those not read
    yet. Returns how many snapshots were read."""
    pbs_id = canonical_ids(db.list_pbs_connections()).get(conn["id"], conn["id"])
    db.replace_pbs_snapshots(pbs_id, listed)
    recount = db.forget_pbs_chunks(pbs_id)  # guests a snapshot was pruned from
    indexed = db.pbs_indexed_snapshots(pbs_id)
    pending: dict[Group, list[dict[str, Any]]] = {}
    for (store, ns), rows in listed.items():
        for row in rows:
            if not row.get("finished", True):  # still being written: no index to read yet
                continue
            group = (store, ns, row["backup_type"], row["backup_id"])
            # A finished snapshot without an index file (every disk excluded
            # from the backup) is read too: it has no chunks.
            if (*group, row["backup_time"]) not in indexed:
                pending.setdefault(group, []).append(row)

    budget = INDEX_BYTES_PER_SYNC
    read = 0
    waiting = {group[0] for group in pending}  # datastores with something left to read
    denied: set[str] = set()
    readable: set[str] = set()
    changed = {group[0] for group in recount}

    # Guests with small index files first: a guest with a huge disk (hundreds
    # of MB of index per snapshot) uses up the budget of many syncs and must
    # not keep the others waiting behind it.
    def effort(group: Group) -> tuple[int, Group]:
        return max((int(row.get("index_bytes") or 0) for row in pending.get(group, [])), default=0), group

    for group in sorted(set(pending) | recount, key=effort):
        store = group[0]
        if group not in recount and (budget <= 0 or store in denied):
            continue
        chunks = GroupChunks(*db.load_pbs_group_chunks(pbs_id, group))
        added = False
        for row in sorted(pending.get(group, []), key=lambda r: r["backup_time"]):
            if budget <= 0 or store in denied:
                break
            try:
                digests = np.empty(0, dtype=_DIGEST)
                for archive in row.get("archives") or []:
                    data = _download(conn, group, row["backup_time"], archive)
                    budget -= len(data)
                    digests = _digests(np.concatenate([digests, index_digests(data)]))
                    del data
            except PBSSyncError as exc:
                if exc.status in (401, 403):
                    denied.add(store)
                    logger.info("PBS %s: reading index files of %s refused", conn.get("name"), store)
                else:  # e.g. pruned since it was listed
                    logger.info("PBS %s: index of %s/%s not read: %s", conn.get("name"), group, row["backup_time"], exc)
                continue
            except ValueError as exc:
                logger.warning("PBS %s: index of %s/%s: %s", conn.get("name"), group, row["backup_time"], exc)
                continue
            chunks.add(row["backup_time"], digests)
            if row.get("archives"):
                readable.add(store)
            added = True
            read += 1
        if added or group in recount:
            chunks.compact()
            db.save_pbs_group_chunks(pbs_id, group, *chunks.stored())
            changed.add(store)

    stores = sorted({store for store, _ns in listed})
    for store in stores:
        # Refused stays refused until an index file is read — or nothing is
        # left to read, so the note cannot outlive its reason.
        state = True if store in denied else (False if store in readable or store not in waiting else None)
        db.save_pbs_store_space(pbs_id, store, *_gc_counts(conn, store), state)
        # Counted again when a guest's chunks changed — or never were in full.
        if store in changed or (db.get_pbs_store_space(pbs_id, store) or {}).get("counted_chunks") is None:
            db.save_pbs_counted_chunks(pbs_id, store, different_chunks(db.pbs_store_digests(pbs_id, store)))
    return read


def usage(pbs_id: int, store: str) -> dict[str, Any]:
    """The guests with backups on this datastore and what they take, largest
    first: `bytes` for all chunks their snapshots need (None while not read)."""
    canon = canonical_ids(db.list_pbs_connections())
    pbs_id = canon.get(pbs_id, pbs_id)
    space = db.get_pbs_store_space(pbs_id, store) or {}
    disk_bytes, disk_chunks = space.get("disk_bytes"), space.get("disk_chunks")
    # Mean size of a chunk on disk; before the first garbage collection only
    # the uncompressed size of a chunk is known.
    chunk_bytes = disk_bytes / disk_chunks if disk_bytes and disk_chunks else None
    chunk_source = "gc" if chunk_bytes else None
    per_chunk = chunk_bytes or _FIXED_CHUNK
    counted = space.get("counted_chunks")
    capacity = db.pbs_store_capacity([conn_id for conn_id, same in canon.items() if same == pbs_id], store) or {}
    # The counted chunks cannot take more than the datastore has in use: where
    # the estimate says so (no garbage collection yet, or an old one), a chunk
    # is what is in use divided by the chunks counted.
    used = capacity.get("used_bytes")
    if counted and used and counted * per_chunk > used:
        chunk_bytes = per_chunk = used / counted
        chunk_source = "used"
    groups: list[dict[str, Any]] = []
    for row in db.pbs_space_groups(pbs_id, store):
        chunks = row["chunks"]
        groups.append(
            {
                "ns": row["ns"],
                "backup_type": row["backup_type"],
                "backup_id": row["backup_id"],
                "name": row["name"] or "",
                "snapshots": row["snapshots"],
                "known": row["known"],
                "chunks": chunks,
                "bytes": int(chunks * per_chunk) if chunks is not None else None,
            }
        )
    groups.sort(key=lambda g: (-(g["bytes"] or 0), g["ns"], g["backup_id"]))
    return {
        "groups": groups,
        # Every chunk of these guests once: what they take together.
        "counted_bytes": int(counted * per_chunk) if counted is not None else None,
        "total_bytes": capacity.get("total_bytes"),
        "used_bytes": capacity.get("used_bytes"),
        "avail_bytes": capacity.get("avail_bytes"),
        "snapshots": sum(g["snapshots"] for g in groups),
        "known": sum(g["known"] for g in groups),
        "chunk_bytes": int(chunk_bytes) if chunk_bytes else None,
        "chunk_source": chunk_source,
        "denied": bool(space.get("denied")),
    }
