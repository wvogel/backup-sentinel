"""Sentinel's emergency backup jobs on PVE (stage 3; filled in by task 6).

Until then only `is_emergency_run`: whether a finished scheduled vzdump run of a cluster is one of Sentinel's
own emergency jobs (the observer then lets the node settle until the snapshots are listed). No job exists yet,
so none is.
"""

from __future__ import annotations

from datetime import datetime


def is_emergency_run(cluster_id: int, started: datetime) -> bool:
    return False
