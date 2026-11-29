"""Which group a running PBS sync job is copying right now, read from its task log.

Pure: log lines in, a value out. PBS (4.x) logs per group, every line prefixed
with the group in brackets:

    [vm/103]: 2026-11-20T19:15:01Z: start sync
    [vm/103]: 2026-11-20T19:15:01Z/drive-scsi4.img.fidx: sync archive
    [vm/103]: 2026-11-20T19:15:01Z/drive-scsi4.img.fidx: downloaded 22.703 GiB (50.481 MiB/s)
    [vm/103]: 2026-11-20T19:15:01Z: sync done
    [vm/103]: percentage done: 4.00% (1/25 groups)

A group is in flight from its `start sync` to its `sync done`; an archive is
done after its `downloaded` line and running after `sync archive` until then.
There is no percentage inside one archive. Lines this module does not know
are ignored, never an error.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

_BRACKET_RE = re.compile(r"^\[([^\]]+)\]:\s*(.*)$")
_GROUP_RE = re.compile(r"(?:^|/)((?:vm|ct)/\d+|host/[^/\]\s]+)$")
_SNAP = r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)"
_START_RE = re.compile(rf"^{_SNAP}: start sync$")
_END_RE = re.compile(rf"^{_SNAP}: (?:sync done|no data changes)$")
_ARCHIVE_RE = re.compile(rf"^{_SNAP}/(\S+): sync archive$")
_DOWNLOADED_RE = re.compile(rf"^{_SNAP}/(\S+): downloaded (.+?) \(([^()]+)\)$")
_PERCENT_RE = re.compile(r"percentage done:\s*([\d.]+)\s*%\s*\((\d+)/(\d+) groups")
_FOUND_RE = re.compile(r"^Found (\d+) groups? to sync")
_HEADER_RE = re.compile(r"^Syncing datastore '[^']*', (?:root namespace|namespace '([^']*)') into ")

# What a snapshot's volumes are; blobs (config, log) and the container catalog are not volumes.
_VOLUME_SUFFIXES = (".fidx", ".didx")
_NOT_VOLUMES = ("catalog.pcat1.didx",)


def is_volume(archive: str) -> bool:
    return archive.endswith(_VOLUME_SUFFIXES) and archive not in _NOT_VOLUMES


@dataclass
class SyncNow:
    """The group a sync job is copying."""

    group: str  # "vm/103", "ct/200", "host/name"
    snapshot: str  # "2026-11-20T19:15:01Z"
    archives_done: dict[str, tuple[str, str]] = field(default_factory=dict)  # name -> (size text, rate text)
    archive_running: str | None = None
    groups_done: int | None = None
    groups_total: int | None = None
    percent: float | None = None
    # False when the read log starts after the group's `start sync`: archives done earlier are not in it.
    complete: bool = True
    # The source namespace the job's last header line names (None: not in the lines read; "" = root).
    source_ns: str | None = None


def parse(lines: Iterable[str]) -> SyncNow | None:
    """The group in flight in these log lines (the whole log or its tail), or None."""
    current: SyncNow | None = None
    percent: tuple[float, int, int] | None = None
    total: int | None = None
    source_ns: str | None = None

    def open_(group: str, snapshot: str, complete: bool) -> SyncNow:
        return SyncNow(group=group, snapshot=snapshot, complete=complete)

    for raw in lines:
        text = str(raw).strip()
        if not text:
            continue
        header = _HEADER_RE.match(text)
        if header:
            source_ns = header.group(1) or ""
            continue
        found = _FOUND_RE.match(text)
        if found:
            total = int(found.group(1))
            continue
        bracket = _BRACKET_RE.match(text)
        if not bracket:
            continue
        message = bracket.group(2).strip()
        counted = _PERCENT_RE.search(message)
        if counted:
            percent = (float(counted.group(1)), int(counted.group(2)), int(counted.group(3)))
            continue
        named = _GROUP_RE.search(bracket.group(1).strip())
        if not named:
            continue
        group = named.group(1)
        if m := _START_RE.match(message):
            current = open_(group, m.group(1), True)
        elif m := _END_RE.match(message):
            if current and (current.group, current.snapshot) == (group, m.group(1)):
                current = None
        elif m := _ARCHIVE_RE.match(message):
            if not current or (current.group, current.snapshot) != (group, m.group(1)):
                current = open_(group, m.group(1), False)  # its start is before the lines read
            current.archive_running = m.group(2) if is_volume(m.group(2)) else None
        elif m := _DOWNLOADED_RE.match(message):
            if not current or (current.group, current.snapshot) != (group, m.group(1)):
                current = open_(group, m.group(1), False)
            name = m.group(2)
            if is_volume(name):
                current.archives_done[name] = (m.group(3), m.group(4))
            if current.archive_running == name:
                current.archive_running = None
    if current is None:
        return None
    current.source_ns = source_ns
    if percent:
        current.percent, current.groups_done, current.groups_total = percent[0], percent[1], percent[2]
    elif total is not None:
        current.groups_total = total
    return current
