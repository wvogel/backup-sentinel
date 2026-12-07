"""What the reports read of the conductor's own work (stage 5): own tasks, the decisions per day
(migration 38) and the conductor's audit entries. Imported directly, not through `app.db`.

The only write here is the daily roll-up of `conductor_decisions` (mode 'active') into
`conductor_decision_days`: the decisions are trimmed after 14 days, the monthly report needs a month.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.db_core import connect

_ROLLUP_LOCK = 0x42534344  # pg advisory lock key of the roll-up ("BSCD")


def rollup_decision_days(since_day: date, tz: str) -> int:
    """Replace the rows of every local day >= `since_day` by a count over conductor_decisions (mode
    'active'), in one transaction; idempotent. Returns the number of rows written."""
    with connect() as conn, conn.cursor() as cur:
        # One roll-up at a time (the hourly loop and a report being built): the delete and insert of another
        # would otherwise collide on the primary key.
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_ROLLUP_LOCK,))
        cur.execute("DELETE FROM conductor_decision_days WHERE day >= %s", (since_day,))
        cur.execute(
            "INSERT INTO conductor_decision_days (day, pbs_host, store, kind, reason, n)"
            " SELECT (decided_at AT TIME ZONE %s)::date AS day, pbs_host, store, kind, reason, count(*)"
            " FROM conductor_decisions WHERE mode = 'active' AND decided_at >= (%s::date::timestamp AT TIME ZONE %s)"
            " GROUP BY 1, 2, 3, 4, 5",
            (tz, since_day, tz),
        )
        written = cur.rowcount
        conn.commit()
    return written


def own_tasks_between(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Backup Sentinel's own tasks started in [start, end), oldest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pbs_host, store, ns, grp, kind, started_at, ended_at, ok, detail, snapshot_time"
            " FROM conductor_tasks WHERE started_at >= %s AND started_at < %s ORDER BY started_at, id",
            (start, end),
        )
        return [dict(row) for row in cur.fetchall()]


def decision_days_between(first: date, last: date) -> list[dict[str, Any]]:
    """The roll-up rows of the local days first..last (both included)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT day, pbs_host, store, kind, reason, n FROM conductor_decision_days"
            " WHERE day >= %s AND day <= %s ORDER BY day, pbs_host, store, kind, reason",
            (first, last),
        )
        return [dict(row) for row in cur.fetchall()]


def conductor_audit_between(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The conductor's audit entries (key 'conductor.*') written in [start, end), oldest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT key, old_value AS target, new_value AS details, created_at FROM settings_audit_log"
            " WHERE key LIKE 'conductor.%%' AND created_at >= %s AND created_at < %s ORDER BY created_at, id",
            (start, end),
        )
        return [dict(row) for row in cur.fetchall()]


def route_pull_states() -> dict[int, dict[str, Any]]:
    """Per route: the end of Backup Sentinel's last successful and last failed own pull, and the start and UPID of
    an own pull still open (the cluster diagram's line of a route Backup Sentinel pulls; DB only)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT route_id, MAX(ended_at) FILTER (WHERE ok) AS last_ok,"
            " MAX(ended_at) FILTER (WHERE ok = FALSE) AS last_failed,"
            " MIN(started_at) FILTER (WHERE ended_at IS NULL) AS open_since,"
            " (ARRAY_AGG(upid ORDER BY started_at DESC) FILTER (WHERE ended_at IS NULL AND upid <> ''))[1]"
            " AS open_upid FROM conductor_tasks WHERE kind = 'sync' AND route_id IS NOT NULL GROUP BY route_id"
        )
        return {int(r["route_id"]): dict(r) for r in cur.fetchall()}
