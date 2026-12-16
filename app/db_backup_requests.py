"""Backups on request ("Jetzt sichern", migration 54): one `conductor_backup_requests` row per request.

A request is OPEN while `outcome` is NULL (at most one per guest: partial unique index). It ends `ok` (its backup
ran; the snapshot it made is stored with it), `failed`, `expired` (not started in time) or `withdrawn`. A request
that ended `ok` with `protect_until` set carries a protection: `protected_at` when Backup Sentinel's protect
succeeded, `released_at` / `release` when it is over (`expired`: the days passed, `manual`: ended early by the
operator, `foreign`: a human set or removed the flag, `gone`: the snapshot no longer exists, `never`: no protect
succeeded in time). `notes_at`: the comment was written into the snapshot's notes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg

from app.db_core import connect

__all__ = [
    "BackupRequestOpen",
    "ask_request_release",
    "count_request_protections",
    "create_backup_request",
    "end_backup_request",
    "get_backup_request",
    "guest_is_template",
    "list_backup_requests",
    "mark_request_notes",
    "mark_request_protected",
    "open_backup_requests",
    "own_tasks_by_id",
    "release_backup_request",
    "request_notes",
    "request_protections",
    "request_snapshots_pending",
    "set_backup_request_snapshot",
    "set_backup_request_task",
]


class BackupRequestOpen(Exception):
    """The guest has an open request already."""


def create_backup_request(
    *,
    cluster_id: int,
    vmid: int,
    run: str,
    comment: str,
    protect_days: int,
    requested_by: str,
    requested_at: datetime,
    not_before: datetime,
    expires_at: datetime,
) -> int:
    """Store a request; returns its id. Raises `BackupRequestOpen` when the guest has an open one."""
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conductor_backup_requests (cluster_id, vmid, run, comment, protect_days, requested_by,"
                " requested_at, not_before, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (cluster_id, vmid, run, comment, protect_days, requested_by, requested_at, not_before, expires_at),
            )
            request_id = cur.fetchone()["id"]
            conn.commit()
    except psycopg.errors.UniqueViolation as exc:
        raise BackupRequestOpen(f"guest {vmid} of cluster {cluster_id} has an open request") from exc
    return int(request_id)


def get_backup_request(request_id: int) -> dict[str, Any] | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_backup_requests WHERE id = %s", (request_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def open_backup_requests(cluster_id: int | None = None) -> list[dict[str, Any]]:
    """The open requests (of one cluster, or of all), oldest first."""
    with connect() as conn, conn.cursor() as cur:
        if cluster_id is None:
            cur.execute("SELECT * FROM conductor_backup_requests WHERE outcome IS NULL ORDER BY requested_at, id")
        else:
            cur.execute(
                "SELECT * FROM conductor_backup_requests WHERE outcome IS NULL AND cluster_id = %s"
                " ORDER BY requested_at, id",
                (cluster_id,),
            )
        return [dict(row) for row in cur.fetchall()]


def list_backup_requests(cluster_id: int, vmid: int | None = None, *, since: datetime) -> list[dict[str, Any]]:
    """What the page shows: the open requests, those made at or after `since` and those whose protection is not
    over - of one guest or of the whole cluster, newest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_backup_requests WHERE cluster_id = %s AND (%s::int IS NULL OR vmid = %s)"
            " AND (outcome IS NULL OR requested_at >= %s"
            "      OR (outcome = 'ok' AND protect_until IS NOT NULL AND released_at IS NULL))"
            " ORDER BY requested_at DESC, id DESC",
            (cluster_id, vmid, vmid, since),
        )
        return [dict(row) for row in cur.fetchall()]


def end_backup_request(request_id: int, *, outcome: str, at: datetime, detail: str = "") -> bool:
    """End an OPEN request; False when it was not open any more (nothing changed)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_backup_requests SET outcome = %s, ended_at = %s, detail = %s"
            " WHERE id = %s AND outcome IS NULL",
            (outcome, at, detail, request_id),
        )
        changed = cur.rowcount == 1
        conn.commit()
    return changed


def set_backup_request_task(
    request_id: int, task_id: int, *, pbs_host: str = "", store: str = "", ns: str = "", grp: str = ""
) -> bool:
    """The own backup started for the request (its latest one) and the group it writes. False: the request is
    not open any more (withdrawn or expired meanwhile) - nothing is linked and its backup must not start."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_backup_requests SET task_id = %s, pbs_host = %s, store = %s, ns = %s, grp = %s"
            " WHERE id = %s AND outcome IS NULL",
            (task_id, pbs_host, store, ns, grp, request_id),
        )
        linked = cur.rowcount == 1
        conn.commit()
    return linked


def set_backup_request_snapshot(
    request_id: int,
    *,
    pbs_host: str,
    store: str,
    ns: str,
    grp: str,
    snapshot_time: datetime,
    protect_until: datetime | None,
) -> None:
    """The snapshot the request's backup made and until when it stays protected (None: no protection)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_backup_requests SET pbs_host = %s, store = %s, ns = %s, grp = %s, snapshot_time = %s,"
            " protect_until = %s WHERE id = %s",
            (pbs_host, store, ns, grp, snapshot_time, protect_until, request_id),
        )
        conn.commit()


def own_tasks_by_id(task_ids: list[int]) -> dict[int, dict[str, Any]]:
    """The own tasks (`conductor_tasks`) of these ids."""
    if not task_ids:
        return {}
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_tasks WHERE id = ANY(%s)", (list(task_ids),))
        return {row["id"]: dict(row) for row in cur.fetchall()}


def request_protections() -> list[dict[str, Any]]:
    """Requests whose snapshot is known and whose protection is not over, oldest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_backup_requests WHERE outcome = 'ok' AND snapshot_time IS NOT NULL"
            " AND protect_until IS NOT NULL AND released_at IS NULL ORDER BY id"
        )
        return [dict(row) for row in cur.fetchall()]


def guest_is_template(cluster_id: int, vmid: int) -> bool:
    """Whether the guest was a template at the last PVE sync."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT is_template FROM vms WHERE cluster_id = %s AND vmid = %s", (cluster_id, vmid))
        row = cur.fetchone()
    return bool(row and row["is_template"])


def count_request_protections(pbs_host: str, store: str) -> int:
    """How many snapshots on the datastore carry a protection of a requested backup that is not over."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM conductor_backup_requests WHERE outcome = 'ok' AND protected_at IS NOT NULL"
            " AND released_at IS NULL AND pbs_host = %s AND store = %s",
            (pbs_host, store),
        )
        return int(cur.fetchone()["n"])


def request_snapshots_pending(since: datetime) -> list[dict[str, Any]]:
    """Requests that ended OK at or after `since`, want a protection or a comment, and whose snapshot is not
    identified yet (the backup's log was not readable when it ended)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_backup_requests WHERE outcome = 'ok' AND snapshot_time IS NULL AND grp <> ''"
            " AND (protect_days > 0 OR comment <> '') AND ended_at >= %s ORDER BY id",
            (since,),
        )
        return [dict(row) for row in cur.fetchall()]


def mark_request_protected(request_id: int, at: datetime) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_backup_requests SET protected_at = %s WHERE id = %s AND protected_at IS NULL",
            (at, request_id),
        )
        conn.commit()


def ask_request_release(request_id: int, at: datetime) -> bool:
    """The operator ends a protection early: remembered, carried out by the plan. False: nothing to end."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_backup_requests SET release_asked_at = %s WHERE id = %s AND outcome = 'ok'"
            " AND protect_until IS NOT NULL AND released_at IS NULL AND release_asked_at IS NULL",
            (at, request_id),
        )
        changed = cur.rowcount == 1
        conn.commit()
    return changed


def release_backup_request(request_id: int, *, at: datetime, release: str) -> None:
    """The protection is over (see the module docstring for `release`)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_backup_requests SET released_at = %s, release = %s WHERE id = %s AND released_at IS NULL",
            (at, release, request_id),
        )
        conn.commit()


def request_notes() -> list[dict[str, Any]]:
    """Requests with a comment whose snapshot is known and whose notes are not written yet."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_backup_requests WHERE outcome = 'ok' AND snapshot_time IS NOT NULL"
            " AND comment <> '' AND notes_at IS NULL ORDER BY id"
        )
        return [dict(row) for row in cur.fetchall()]


def mark_request_notes(request_id: int, at: datetime) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_backup_requests SET notes_at = %s WHERE id = %s", (at, request_id))
        conn.commit()
