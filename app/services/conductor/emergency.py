"""Sentinel's emergency prune jobs on a datastore it conducts (filled by Task 10).

The takeover calls `ensure` once the datastore's own prune jobs are disabled, the hand-back calls
`remove` after their restore: the one hook between the takeover and the emergency jobs. Until Task 10
fills them in, both are explicit no-ops: no emergency prune job exists yet.
"""

from __future__ import annotations

from datetime import datetime


def ensure(pbs_host: str, store: str, now: datetime) -> None:
    """Create or move forward Sentinel's emergency prune jobs of the datastore (filled by Task 10)."""
    return None


def remove(pbs_host: str, store: str) -> None:
    """Remove Sentinel's emergency prune jobs of the datastore (filled by Task 10)."""
    return None
