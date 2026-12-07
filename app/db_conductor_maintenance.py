"""A cluster's maintenance windows (migration 41): `conductor_maintenance`, one row per window.

A one-time window has `start_at` (UTC); a weekly one `weekday` (Monday = 0) and `start_time` (local, the app's
time zone). "End now" ends only the occurrence that holds: `ended_occurrence_start` names it, `ended_at` /
`ended_by` say when and who. The occurrences are computed by `app.services.conductor.maintenance`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.db_core import connect

__all__ = [
    "delete_maintenance",
    "end_maintenance_occurrence",
    "extend_maintenance_occurrence",
    "get_maintenance",
    "insert_maintenance",
    "list_maintenance",
    "trim_maintenance",
    "update_maintenance",
]

_COLUMNS = (
    "id, cluster_id, kind, start_at, weekday, start_time, duration_minutes, reason, created_by, created_at,"
    " updated_by, updated_at, ended_occurrence_start, ended_at, ended_by, extended_occurrence_start,"
    " extended_minutes, extended_by"
)


def list_maintenance(cluster_id: int | None = None) -> list[dict[str, Any]]:
    """Every window (of one cluster), oldest first."""
    with connect() as conn, conn.cursor() as cur:
        if cluster_id is None:
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            cur.execute(f"SELECT {_COLUMNS} FROM conductor_maintenance ORDER BY cluster_id, id")  # nosec B608
        else:
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            cur.execute(
                f"SELECT {_COLUMNS} FROM conductor_maintenance WHERE cluster_id = %s ORDER BY id",  # nosec B608
                (cluster_id,),
            )
        return [dict(row) for row in cur.fetchall()]


def get_maintenance(window_id: int) -> dict[str, Any] | None:
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(f"SELECT {_COLUMNS} FROM conductor_maintenance WHERE id = %s", (window_id,))  # nosec B608
        row = cur.fetchone()
        return dict(row) if row else None


def insert_maintenance(cluster_id: int, fields: dict[str, Any], by: str, at: datetime) -> int:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conductor_maintenance (cluster_id, kind, start_at, weekday, start_time, duration_minutes,"
            " reason, created_by, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (cluster_id, fields["kind"], fields["start_at"], fields["weekday"], fields["start_time"],
             fields["duration_minutes"], fields["reason"], by, at),
        )  # fmt: skip
        window_id = int(cur.fetchone()["id"])
        conn.commit()
    return window_id


def update_maintenance(window_id: int, fields: dict[str, Any], by: str, at: datetime) -> None:
    """Replace the window's schedule and reason; an earlier "end now" or extension no longer applies (the times
    changed)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_maintenance SET kind = %s, start_at = %s, weekday = %s, start_time = %s,"
            " duration_minutes = %s, reason = %s, updated_by = %s, updated_at = %s,"
            " ended_occurrence_start = NULL, ended_at = NULL, ended_by = NULL,"
            " extended_occurrence_start = NULL, extended_minutes = NULL, extended_by = NULL WHERE id = %s",
            (fields["kind"], fields["start_at"], fields["weekday"], fields["start_time"], fields["duration_minutes"],
             fields["reason"], by, at, window_id),
        )  # fmt: skip
        conn.commit()


def delete_maintenance(window_id: int) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM conductor_maintenance WHERE id = %s", (window_id,))
        conn.commit()


def end_maintenance_occurrence(window_id: int, occurrence_start: datetime, at: datetime, by: str) -> None:
    """End the occurrence that began at `occurrence_start` at `at` (the series itself goes on)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_maintenance SET ended_occurrence_start = %s, ended_at = %s, ended_by = %s WHERE id = %s",
            (occurrence_start, at, by, window_id),
        )
        conn.commit()


def extend_maintenance_occurrence(window_id: int, occurrence_start: datetime, minutes: int, by: str) -> None:
    """The occurrence that began at `occurrence_start` lasts `minutes` longer in all (the series itself keeps
    its duration)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_maintenance SET extended_occurrence_start = %s, extended_minutes = %s,"
            " extended_by = %s WHERE id = %s",
            (occurrence_start, minutes, by, window_id),
        )
        conn.commit()


def trim_maintenance(before: datetime) -> int:
    """Delete the one-time windows over before `before` (their end, or when they were ended); returns how many."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM conductor_maintenance WHERE kind = 'once' AND"
            " LEAST(start_at + (duration_minutes + CASE WHEN extended_occurrence_start = start_at"
            " THEN COALESCE(extended_minutes, 0) ELSE 0 END) * INTERVAL '1 minute',"
            " CASE WHEN ended_occurrence_start = start_at THEN ended_at END) < %s",
            (before,),
        )
        trimmed = cur.rowcount
        conn.commit()
    return trimmed
