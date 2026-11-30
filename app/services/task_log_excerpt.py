"""The part of a task log that says why an own task failed (pure, no I/O).

PBS often ends a failed task with a summary only ("TASK ERROR: verification failed - please check the log for
details"); the reason is in the lines before it. `excerpt(lines)` keeps the lines that match an error pattern (in
log order, each text once) plus the last TAIL lines, at most MAX_LINES lines and MAX_BYTES bytes; where lines were
left out it puts ONE marker line (`SKIP_FORMAT`, the view translates it). A line read from the log FILE starts with
a timestamp ("2026-11-29T21:30:42+01:00: "), a line read through the API does not: both are matched alike.
`error_lines(text)` and `first_reason(text)` read a stored excerpt back (notifications, the table's short reason).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

TAIL = 15
MAX_LINES = 60
MAX_BYTES = 8 * 1024
LINE_MAX = 500  # characters of one line (a line is cut, not marked)
SKIP_FORMAT = "… {count} …"  # the one marker of left-out lines (view: conductor.rt_log_skipped)
_SKIP = re.compile(r"^… (\d+) …$")

_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?: ?")
_ERROR = re.compile(
    r"\berrors?\b|\bfailed\b|\bfailure\b|\bcorrupt\b|\bmissing\b|\bunable\b|\bcan(?:'|no)t\b|\bcould not\b"
    r"|\bwrong\b|\bno such\b|^TASK (?:ERROR|WARN)|^WARN(?:ING)?S?\b|^ERROR\b",
    re.I,
)
_NO_ERRORS = re.compile(r"\(0 errors?\)", re.I)  # a successful step's statistics
# Pure progress: never a reason, whatever word it carries.
_PROGRESS = re.compile(r"^(?:percentage done:|processed \d+%|marked \d+%|INFO: +\d+% \()", re.I)
_SUMMARY = re.compile(r"^TASK (?:ERROR|WARN|OK)", re.I)
_STATS = re.compile(r"\(\d+ errors?\)\s*$", re.I)


def strip_stamp(line: str) -> str:
    """The text of a log line without the timestamp the log file puts in front."""
    return _STAMP.sub("", line, count=1)


def is_error(line: str) -> bool:
    text = strip_stamp(line).strip()
    return bool(text) and not _NO_ERRORS.search(text) and not _PROGRESS.match(text) and bool(_ERROR.search(text))


def _cut(line: str) -> str:
    return line.rstrip()[:LINE_MAX]


def _render(lines: list[str], keep: list[int]) -> str:
    out: list[str] = []
    previous = -1
    for index in keep:
        if index > previous + 1:
            out.append(SKIP_FORMAT.format(count=index - previous - 1))
        out.append(_cut(lines[index]))
        previous = index
    return "\n".join(out)  # (the tail always reaches the end of the log)


def excerpt(lines: Iterable[str]) -> str:
    """The error lines (each text once, in order) and the last TAIL lines of a task log, capped; "" when the
    log is empty. Leaves out first the later error lines, never the tail."""
    lines = [str(line) for line in lines]
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    tail = set(range(max(0, len(lines) - TAIL), len(lines)))
    seen: set[str] = set()
    errors: list[int] = []
    for index, line in enumerate(lines):
        if index in tail or not is_error(line):
            continue
        text = strip_stamp(line).strip()
        if text in seen:
            continue
        seen.add(text)
        errors.append(index)
    # as many of the first error lines as fit: lines = kept lines + one marker per gap. An error line splits the
    # gap it lies in (between the previous kept line, or the start, and the tail) into the part before it and the
    # part after it; either may be empty.
    first_tail = min(tail)
    count = len(tail) + (1 if first_tail > 0 else 0)
    kept: list[int] = []
    for index in errors:
        previous = kept[-1] if kept else -1
        extra = (1 if index > previous + 1 else 0) + (1 if index < first_tail - 1 else 0)
        if count + extra > MAX_LINES:
            break
        kept.append(index)
        count += extra
    errors = kept
    while True:
        text = _render(lines, sorted(set(errors) | tail))
        if len(text.encode()) <= MAX_BYTES or not errors:
            break
        errors.pop()
    if len(text.encode()) > MAX_BYTES:  # only the tail is left and it is still too long: its last lines
        text = text.encode()[-MAX_BYTES:].decode(errors="ignore").partition("\n")[2]
    return text


def error_lines(text: str | None, limit: int = 5) -> list[str]:
    """The first `limit` error lines of a stored excerpt, without timestamps and markers."""
    out: list[str] = []
    for line in str(text or "").splitlines():
        if _SKIP.match(line) or not is_error(line):
            continue
        out.append(strip_stamp(line).strip())
        if len(out) >= limit:
            break
    return out


def first_reason(text: str | None) -> str:
    """The first error line that says something: not PBS's summary ("TASK ERROR: ..."), not a list's heading
    ("...:"), not a step's error count ("... (1 errors)"). "" when there is none."""
    for line in error_lines(text, limit=MAX_LINES):
        if _SUMMARY.match(line) or line.endswith(":") or _STATS.search(line):
            continue
        return line
    return ""


def skipped(line: str) -> int | None:
    """The count of a marker line, None for any other line."""
    found = _SKIP.match(line)
    return int(found.group(1)) if found else None


def notification_lines(text: str | None, limit: int = 5, max_chars: int = 900) -> str:
    """Up to `limit` error lines of an excerpt for a notification (not PBS's summary line: the notification carries
    the exit status already), each at most 200 characters, in all at most `max_chars`; "" when there is none."""
    out: list[str] = []
    size = 0
    for line in [x for x in error_lines(text, MAX_LINES) if not _SUMMARY.match(x)][:limit]:
        line = line[:200]
        if size + len(line) + 1 > max_chars:
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)
