"""The ids of Backup Sentinel's own sync jobs on an offsite PBS (pure, stage 4).

A route (source datastore/namespace -> offsite datastore/namespace) gets up to MAX_SLOTS pull slot jobs
(`bs-pull-<key>-<slot>`, no schedule, run on demand) and one emergency sync job (`bs-esync-<key>`, fires
once if Backup Sentinel goes silent). `<key>` is the first 16 hex digits of the SHA-256 of the route's six place
fields, so the id is stable and fits PBS's 32 characters. An id alone never makes a job Backup Sentinel's: the
writer also requires the comment to start with MARK.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

PULL_JOB_PREFIX = "bs-pull-"
EMERGENCY_SYNC_PREFIX = "bs-esync-"
MAX_SLOTS = 4
_FIELDS = ("src_host", "src_store", "src_ns", "dst_host", "dst_store", "dst_ns")


def route_key(route: Mapping[str, Any]) -> str:
    raw = "|".join(str(route.get(f) or "") for f in _FIELDS)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def pull_job_id(route: Mapping[str, Any], slot: int) -> str:
    if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < MAX_SLOTS:
        raise ValueError(f"slot must be 0..{MAX_SLOTS - 1}: {slot!r}")
    return f"{PULL_JOB_PREFIX}{route_key(route)}-{slot}"


def emergency_sync_job_id(route: Mapping[str, Any], generation: int = 0) -> str:
    """`bs-esync-<key>`; a further generation (`-g<n>`) when a foreign job already holds the id."""
    base = f"{EMERGENCY_SYNC_PREFIX}{route_key(route)}"
    return base if not generation else f"{base}-g{int(generation)}"


def is_own_pull_job(job_id: str) -> bool:
    return isinstance(job_id, str) and job_id.startswith(PULL_JOB_PREFIX)


def is_emergency_sync_job(job_id: str) -> bool:
    return isinstance(job_id, str) and job_id.startswith(EMERGENCY_SYNC_PREFIX)
