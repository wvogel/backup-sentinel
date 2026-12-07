"""Snapshots without a comment get their guest's name (v4.20.1; no I/O here, the executor reads and writes).

PVE writes the guest's name into a snapshot's notes through the backup's `notes-template`; a backup started
without one leaves a bare group on the PBS, and a pull copies it as bare. Which snapshot belongs to which guest
is known by its place alone (PBS, datastore, namespace, group: `guest_names`), so a listed, finished snapshot
without a comment in a guest's backup target or offsite copy is named after that guest - on datastores switched
to `active` only, newest first, at most MAX_NOTES_PER_DATASTORE per datastore and cycle. A group two guests
claim is nobody's; a guest without a name is left alone. A comment that exists is never replaced: the executor
reads the live notes right before each write.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.services.conductor.model import DsKey, GroupKey

MAX_NOTES_PER_DATASTORE = 20


@dataclass(frozen=True)
class Unnamed:
    """One snapshot to name: where it is, its time, the name, and every registration that lists it."""

    key: GroupKey
    time: datetime
    name: str
    pbs_ids: tuple[int, ...]


def wanted(
    rows: Iterable[Mapping[str, Any]],
    hosts: Mapping[int, str],
    active: Iterable[DsKey],
    name_of: Callable[[GroupKey], str | None],
    skip: Callable[[GroupKey, datetime], bool] = lambda _key, _at: False,
) -> list[Unnamed]:
    """`rows`: the listed snapshots without a comment, newest first (`db.list_unnamed_snapshots`); `hosts`:
    PBS registration -> physical host (one PBS may be registered several times and lists a snapshot once per
    registration); `active`: the datastores Backup Sentinel conducts; `name_of`: `guest_names.by_place`."""
    allowed = set(active)
    found: dict[tuple[GroupKey, int], list[int]] = {}
    for row in rows:
        host = hosts.get(row["pbs_id"])
        if host is None or (host, row["store"]) not in allowed:
            continue
        key = (host, row["store"], row["ns"] or "", f"{row['backup_type']}/{row['backup_id']}")
        found.setdefault((key, int(row["backup_time"])), []).append(row["pbs_id"])
    out: list[Unnamed] = []
    taken: dict[DsKey, int] = {}
    names: dict[GroupKey, str | None] = {}
    for (key, epoch), ids in found.items():  # insertion order: newest first
        ds = (key[0], key[1])
        if taken.get(ds, 0) >= MAX_NOTES_PER_DATASTORE:
            continue
        if key not in names:
            names[key] = name_of(key)
        name = " ".join(str(names[key] or "").split())
        at = datetime.fromtimestamp(epoch, UTC)
        if not name or skip(key, at):
            continue
        taken[ds] = taken.get(ds, 0) + 1
        out.append(Unnamed(key, at, name, tuple(sorted(set(ids)))))
    return out
