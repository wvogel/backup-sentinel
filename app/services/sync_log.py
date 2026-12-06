"""Which group a running PBS sync job is copying right now, read from its task log.

Pure: log lines in, a value out. PBS (4.x) logs per group, every line prefixed
with the group in brackets:

    [vm/103]: 2026-11-20T19:15:01Z: start sync
    [vm/103]: 2026-11-20T19:15:01Z/drive-scsi4.img.fidx: sync archive
    [vm/103]: 2026-11-20T19:15:01Z/drive-scsi4.img.fidx: downloaded 22.703 GiB (50.481 MiB/s)
    [vm/103]: 2026-11-20T19:15:01Z: sync done
    [vm/103]: percentage done: 4.00% (1/25 groups)

A snapshot an aborted pull left unfinished starts with `[vm/103]: re-sync snapshot 2026-11-20T19:15:01Z`
instead of `start sync`; PBS names no archive it already holds complete, so those stay "pending" in the
list until the group is done.

A group is in flight from its `start sync` to its `sync done`; an archive is
done after its `downloaded` line and running after `sync archive` until then.
There is no percentage inside one archive. Lines this module does not know
are ignored, never an error.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

# The PBS API returns every log line behind a timestamp ("2026-11-28T07:22:16+01:00: "); the CLI prints none.
_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})): ")
_BRACKET_RE = re.compile(r"^\[([^\]]+)\]:\s*(.*)$")
_GROUP_RE = re.compile(r"(?:^|/)((?:vm|ct)/\d+|host/[^/\]\s]+)$")
_SNAP = r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)"
_START_RE = re.compile(rf"^{_SNAP}: start sync$")
# A snapshot an earlier pull left unfinished is taken up again: no `start sync` line then (seen live, PBS 4.x).
_RESYNC_RE = re.compile(rf"^re-sync snapshot {_SNAP}$")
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


def split_timestamp(text: str) -> tuple[datetime | None, str]:
    """(the line's own timestamp, the line without it); both forms of a log line read alike."""
    match = _TIMESTAMP_RE.match(text)
    if not match:
        return None, text
    try:
        return datetime.fromisoformat(match.group(1)), text[match.end() :]
    except ValueError:
        return None, text[match.end() :]


@dataclass
class SyncNow:
    """A group a sync job is copying."""

    group: str  # "vm/103", "ct/200", "host/name"
    snapshot: str  # "2026-11-20T19:15:01Z"
    archives_done: dict[str, tuple[str, str]] = field(default_factory=dict)  # name -> (size text, rate text)
    archive_running: str | None = None
    groups_done: int | None = None
    groups_total: int | None = None
    percent: float | None = None
    # False when the read log starts after the group's `start sync`: archives done earlier are not in it.
    complete: bool = True
    # The source namespace of the last "Syncing datastore ..." header before the group ("" = root;
    # None: no header known for it, then only the job's own source namespace can be assumed).
    source_ns: str | None = None
    # From the timestamps of the lines, when the log has them: the group's `start sync` and the end of each volume.
    started_at: datetime | None = None
    archive_times: dict[str, datetime] = field(default_factory=dict)  # volume -> when it was finished
    archive_started: dict[str, datetime] = field(default_factory=dict)  # volume -> its `sync archive` line


_FAILED_RE = re.compile(r"\b(?:error|failed)\b", re.IGNORECASE)
_GROUP_DONE_RE = re.compile(
    r"\bgroups\)"
)  # "(1/25 groups)": the group is complete; "... groups, 1/2 snapshots ...": not


def parse_all(lines: Iterable[str], default_ns: str | None = None) -> list[SyncNow]:
    """Every group in flight in these log lines (the whole log or its tail).

    PBS may copy several groups at once; every line names its group, so state is kept per group. A group
    is over at its `sync done` / `no data changes`, at a line that says it failed, and at the job's
    progress line for it (`percentage done ... (n/m groups)`). A log in which the groups never take
    turns is read as sequential: only the group of the last line can still be running. `default_ns` is
    the source namespace of a header outside the lines read, used for groups without one before them."""
    open_groups: dict[str, SyncNow] = {}
    percent: tuple[float, int, int] | None = None
    total: int | None = None
    header: str | None = default_ns
    sequence: list[str] = []  # group of each line, in order
    interleaved = False

    def open_(group: str, snapshot: str, complete: bool) -> SyncNow:
        return SyncNow(group=group, snapshot=snapshot, complete=complete, source_ns=header)

    for raw in lines:
        stamp, text = split_timestamp(str(raw).strip())
        text = text.strip()
        if not text:
            continue
        found_header = _HEADER_RE.match(text)
        if found_header:
            header = found_header.group(1) or ""
            continue
        found = _FOUND_RE.match(text)
        if found:
            total = int(found.group(1))
            continue
        bracket = _BRACKET_RE.match(text)
        if not bracket:
            continue
        message = bracket.group(2).strip()
        named = _GROUP_RE.search(bracket.group(1).strip())
        if not named:
            continue
        group = named.group(1)
        if sequence and sequence[-1] != group and group in sequence:
            interleaved = True  # a group that was left comes back
        sequence.append(group)
        current = open_groups.get(group)
        counted = _PERCENT_RE.search(message)
        if counted:
            percent = (float(counted.group(1)), int(counted.group(2)), int(counted.group(3)))
            if _GROUP_DONE_RE.search(message):
                open_groups.pop(group, None)
            continue
        if m := _START_RE.match(message) or _RESYNC_RE.match(message):
            open_groups[group] = open_(group, m.group(1), True)
            open_groups[group].started_at = stamp
        elif m := _END_RE.match(message):
            if current and current.snapshot == m.group(1):
                del open_groups[group]
        elif m := _ARCHIVE_RE.match(message):
            if not current or current.snapshot != m.group(1):
                current = open_groups[group] = open_(group, m.group(1), False)  # its start is before the lines read
            if is_volume(m.group(2)):  # a blob or the catalog changes nothing about the volume running
                current.archive_running = m.group(2)
                if stamp:
                    current.archive_started[m.group(2)] = stamp
        elif m := _DOWNLOADED_RE.match(message):
            if not current or current.snapshot != m.group(1):
                current = open_groups[group] = open_(group, m.group(1), False)
            name = m.group(2)
            if is_volume(name):
                current.archives_done[name] = (m.group(3), m.group(4))
                if stamp:
                    current.archive_times[name] = stamp
            if current.archive_running == name:
                current.archive_running = None
        elif _FAILED_RE.search(message):
            open_groups.pop(group, None)
    if not interleaved and sequence:
        open_groups = {g: n for g, n in open_groups.items() if g == sequence[-1]}
    result = list(open_groups.values())
    for now in result:
        if percent:
            now.percent, now.groups_done, now.groups_total = percent[0], percent[1], percent[2]
        elif total is not None:
            now.groups_total = total
    return result
