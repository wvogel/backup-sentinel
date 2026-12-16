"""The conductor's backups on Proxmox VE (stage 3): Backup Sentinel's own backups, the clusters' switches and what a
cluster's takeover disabled or created (migration 32).

- An own backup is a `conductor_tasks` row of kind `backup` with the guest's `cluster_id`, `node` and `vmid` and
  its target (`pbs_host`, `store`, `ns`, `grp`). At most ONE open per guest (partial unique index): the last of
  three guards against two backups of one guest (planner, executor, database).
- A cluster's pause/stop is a `conductor_switches` row of scope `cluster` (key = the cluster id), a node's
  maintenance one of scope `node` (key "<cluster id>/<node>").
- A cluster's takeover rows are `conductor_takeover` rows with `cluster_id`, kind `pve_backup_job` (a PVE backup
  job disabled, its config as read) or `emergency_backup` (an own emergency job created); at most one open per
  (cluster, kind, job).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.db_core import connect

__all__ = [
    "EMERGENCY_BACKUP",
    "PVE_BACKUP_JOB",
    "OwnBackupOpen",
    "ack_attention",
    "add_confirmed_targets",
    "attention_acks",
    "cluster_switch_rows",
    "confirmed_targets",
    "list_cluster_takeover",
    "list_own_backups",
    "ok_backup_vmids",
    "open_own_backups",
    "record_own_backup",
    "remember_cluster_takeover",
]

BACKUP = "backup"
PVE_BACKUP_JOB = "pve_backup_job"
EMERGENCY_BACKUP = "emergency_backup"
_CLUSTER_KINDS = (PVE_BACKUP_JOB, EMERGENCY_BACKUP)


class OwnBackupOpen(Exception):
    """The guest has an open own backup already (the partial unique index): nothing recorded."""


def record_own_backup(
    *,
    cluster_id: int,
    node: str,
    vmid: int,
    pbs_host: str,
    store: str,
    ns: str,
    grp: str,
    upid: str = "",
    started_at: datetime,
    detail: str = "",
    ended_at: datetime | None = None,
    ok: bool | None = None,
    request_id: int | None = None,
    request_due: bool = False,
) -> int:
    """Remember a backup Backup Sentinel starts (BEFORE the start: `upid` "" and detail "starting"); returns its id.
    Raises `OwnBackupOpen` when the guest has one open already. `request_id`: the request it is started for
    (`db_backup_requests`), `request_due`: the guest was due by the normal rules as well."""
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conductor_tasks (kind, cluster_id, node, vmid, pbs_host, store, ns, grp, upid,"
                " started_at, ended_at, ok, detail, request_id, request_due)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    BACKUP,
                    cluster_id,
                    node,
                    vmid,
                    pbs_host,
                    store,
                    ns,
                    grp,
                    upid,
                    started_at,
                    ended_at,
                    ok,
                    detail,
                    request_id,
                    bool(request_due),
                ),
            )
            task_id = cur.fetchone()["id"]
            conn.commit()
    except psycopg.errors.UniqueViolation as exc:
        if "idx_conductor_tasks_open_backup" in str(exc):
            raise OwnBackupOpen(f"guest {vmid} of cluster {cluster_id} has an open own backup") from exc
        raise
    return int(task_id)


def open_own_backups(cluster_id: int | None = None) -> list[dict[str, Any]]:
    """Own backups not ended yet (of one cluster, or of all), oldest first."""
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            "SELECT * FROM conductor_tasks WHERE kind = %s AND ended_at IS NULL AND cluster_id IS NOT NULL"  # nosec B608
            + (" AND cluster_id = %s" if cluster_id is not None else "")
            + " ORDER BY id",
            (BACKUP, cluster_id) if cluster_id is not None else (BACKUP,),
        )
        return [dict(row) for row in cur.fetchall()]


def list_own_backups(since: datetime, cluster_id: int | None = None) -> list[dict[str, Any]]:
    """Own backups started or ended at or after `since`, plus every open one, oldest first."""
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            "SELECT * FROM conductor_tasks WHERE kind = %s AND cluster_id IS NOT NULL"  # nosec B608
            " AND (started_at >= %s OR ended_at >= %s OR ended_at IS NULL)"
            + (" AND cluster_id = %s" if cluster_id is not None else "")
            + " ORDER BY id",
            (BACKUP, since, since, cluster_id) if cluster_id is not None else (BACKUP, since, since),
        )
        return [dict(row) for row in cur.fetchall()]


def ok_backup_vmids(cluster_id: int, since: datetime, until: datetime | None = None) -> set[int]:
    """The cluster's guests (vmids) with an OK backup in `backup_events` that started in [since, until) - whoever
    ran it (an emergency job, a PVE job, a manual run, Backup Sentinel)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT v.vmid FROM backup_events be JOIN vms v ON v.id = be.vm_id"
            " WHERE v.cluster_id = %s AND be.status = 'ok' AND be.started_at >= %s"
            " AND (%s::timestamptz IS NULL OR be.started_at < %s::timestamptz)",
            (cluster_id, since, until, until),
        )
        return {row["vmid"] for row in cur.fetchall()}


def remember_cluster_takeover(cluster_id: int, kind: str, job_id: str, original: dict[str, Any], at: datetime) -> int:
    """Remember what a cluster's takeover disables (`pve_backup_job`: the job's config as read) or creates
    (`emergency_backup`) BEFORE the write; returns the row id."""
    if kind not in _CLUSTER_KINDS:
        raise ValueError(f"not a cluster takeover kind: {kind}")
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conductor_takeover (pbs_host, store, kind, job_id, original, taken_at, cluster_id)"
            " VALUES ('', '', %s, %s, %s, %s, %s) RETURNING id",
            (kind, job_id, Jsonb(original), at, cluster_id),
        )
        takeover_id = cur.fetchone()["id"]
        conn.commit()
    return int(takeover_id)


def list_cluster_takeover(cluster_id: int, *, kind: str | None = None, open_only: bool = True) -> list[dict[str, Any]]:
    kinds = [kind] if kind else list(_CLUSTER_KINDS)
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            "SELECT * FROM conductor_takeover WHERE cluster_id = %s AND kind = ANY(%s)"  # nosec B608
            + (" AND restored_at IS NULL" if open_only else "")
            + " ORDER BY id",
            (cluster_id, kinds),
        )
        return [dict(row) for row in cur.fetchall()]


def ack_attention(cluster_id: int, vmid: int, at: datetime) -> None:
    """An admin has seen the guest's double failure: the mark goes until the next one after `at`."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO vm_policies (vm_id, owner_name, criticality, restore_interval_days, restore_required,"
            " rpo_hours, notes, c_attention_ack_at)"
            " SELECT id, 'unassigned', 'medium', NULL, TRUE, 24, '', %s FROM vms WHERE cluster_id = %s AND vmid = %s"
            " ON CONFLICT (vm_id) DO UPDATE SET c_attention_ack_at = EXCLUDED.c_attention_ack_at",
            (at, cluster_id, vmid),
        )
        conn.commit()


def attention_acks(cluster_id: int) -> dict[int, datetime]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT v.vmid, p.c_attention_ack_at FROM vm_policies p JOIN vms v ON v.id = p.vm_id"
            " WHERE v.cluster_id = %s AND p.c_attention_ack_at IS NOT NULL",
            (cluster_id,),
        )
        return {row["vmid"]: row["c_attention_ack_at"] for row in cur.fetchall()}


def cluster_switch_rows(now: datetime) -> list[dict[str, Any]]:
    """The switches of scope `cluster` and `node` that hold at `now` (no limit, or one in the future)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_switches WHERE scope IN ('cluster', 'node') AND (until IS NULL OR until > %s)"
            " ORDER BY scope, key",
            (now,),
        )
        return [dict(row) for row in cur.fetchall()]


_CONFIRMED = "conductor_backup.targets_confirmed."


def confirmed_targets(cluster_id: int) -> set[str]:
    """ "<vmid>@<storage>": a target an admin confirmed although the guest's former job wrote elsewhere (a full
    backup on the new target)."""
    from app.db_settings import get_settings_dict

    raw = get_settings_dict(_CONFIRMED).get(f"{_CONFIRMED}{cluster_id}") or "[]"
    try:
        return {str(x) for x in json.loads(raw)}
    except ValueError:
        return set()


def add_confirmed_targets(cluster_id: int, tokens: set[str] | list[str]) -> None:
    from app.db_settings import save_settings

    merged = sorted(confirmed_targets(cluster_id) | set(tokens))
    save_settings({f"{_CONFIRMED}{cluster_id}": json.dumps(merged)})
