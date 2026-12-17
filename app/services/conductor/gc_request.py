"""A garbage collection on request ("GC jetzt"): an admin asks for a GC of an active datastore ahead of its
interval. The request only makes the GC due at once - every other rule of the planner stays (an idle
datastore, the wait for an interrupted pull, the back-off after a failed GC, stop, pause, maintenance).

One timestamp per datastore (`conductor_datastore.gc_requested_at`). It is open for `EXPIRES` and until a
GC ended successfully after it; an expired or fulfilled one simply no longer counts (nothing is cleaned up)."""

from __future__ import annotations

from datetime import datetime, timedelta

EXPIRES = timedelta(hours=24)


def open_request(requested_at: datetime | None, last_gc_end: datetime | None, now: datetime) -> datetime | None:
    """`requested_at` while the request still counts, else None."""
    if requested_at is None or now >= requested_at + EXPIRES:
        return None
    if last_gc_end is not None and last_gc_end >= requested_at:
        return None
    return requested_at
