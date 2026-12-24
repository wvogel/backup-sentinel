"""Restore runs as the conductor's restore gate reads them (stage 5): queries only, no write.

Imported directly (`from app import db_conductor_restore`), not through `app.db`.
"""

from __future__ import annotations

from typing import Any

from app.db_core import connect

# The gate's rows in conductor_decisions carry this upid prefix (restore_gate.UPID_PREFIX).
_UPID_PREFIX = "restore-run:"


def running_restore_sources() -> list[dict[str, Any]]:
    """Runs with status 'running': where they read from and in which phase they are."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT r.id, r.vm_id, v.vmid, v.guest_type, v.cluster_id, r.source_pbs, r.source_datastore,"
            " r.source_namespace, r.started_at, r.phase"
            " FROM restore_runs r JOIN vms v ON v.id = r.vm_id WHERE r.status = 'running' ORDER BY r.id"
        )
        return [dict(row) for row in cur.fetchall()]


def ended_restore_sources(at: Any) -> list[dict[str, Any]]:
    """Runs that were running at `at` and have ended since: where they read from. The PBS task of such a run
    is still in a state observed at `at`, though nothing reads any more."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT r.id, r.vm_id, v.vmid, v.guest_type, v.cluster_id, r.source_pbs, r.source_datastore,"
            " r.source_namespace FROM restore_runs r JOIN vms v ON v.id = r.vm_id"
            " WHERE r.status <> 'running' AND r.started_at <= %s AND r.finished_at >= %s ORDER BY r.id",
            (at, at),
        )
        return [dict(row) for row in cur.fetchall()]


def queued_restore_runs() -> list[dict[str, Any]]:
    """The queued runs in the queue's order (the same ORDER BY as db_restore.list_queued_runs)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT r.id, r.vm_id, v.vmid, v.guest_type, v.cluster_id, r.trigger, r.queued_at"
            " FROM restore_runs r JOIN vms v ON v.id = r.vm_id WHERE r.status = 'queued'"
            " ORDER BY r.sort_order ASC NULLS LAST, r.queued_at, r.id"
        )
        return [dict(row) for row in cur.fetchall()]


def latest_gate_row(run_id: int) -> dict[str, Any] | None:
    """The newest conductor_decisions row the gate wrote for this run."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_decisions WHERE upid = %s ORDER BY decided_at DESC, id DESC LIMIT 1",
            (f"{_UPID_PREFIX}{run_id}",),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def gate_rows_between(cluster_id: int, since: Any, until: Any) -> list[dict[str, Any]]:
    """The gate's rows of one cluster decided in [since, until), oldest first (timeline, Task 3)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_decisions WHERE cluster_id = %s AND upid LIKE %s"
            " AND kind IN ('restore_test', 'restore_test_manual') AND decided_at >= %s AND decided_at < %s"
            " ORDER BY decided_at, id",
            (cluster_id, f"{_UPID_PREFIX}%", since, until),
        )
        return [dict(row) for row in cur.fetchall()]


def cluster_runs_between(cluster_id: int, since: Any, until: Any, ids: list[int] | None = None) -> list[dict[str, Any]]:
    """Runs of the cluster's guests that started before `until` and were not finished before `since`, the
    queued ones, and the runs `ids` names (the gate's rows point at them) (timeline, Task 3)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT r.id, r.vm_id, v.vmid, v.guest_type, v.name AS vm_name, r.status, r.result, r.trigger,"
            " r.queued_at, r.started_at, r.finished_at, r.source_pbs, r.source_datastore, r.source_namespace,"
            " r.phase, r.percent, r.phase_marks, r.probe_ends_at"
            " FROM restore_runs r JOIN vms v ON v.id = r.vm_id WHERE v.cluster_id = %s"
            " AND (r.status = 'queued' OR r.id = ANY(%s) OR (r.started_at IS NOT NULL AND r.started_at < %s"
            " AND (r.finished_at IS NULL OR r.finished_at >= %s)))"
            " ORDER BY r.id",
            (cluster_id, list(ids or []), until, since),
        )
        return [dict(row) for row in cur.fetchall()]


def recent_phase_timings(limit: int = 20) -> list[dict[str, Any]]:
    """The per-phase seconds of the last restore tests that ran to their end (newest first): what a running
    test's time after its copy is estimated from (restore_timeline.after_copy_seconds)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT phase_timings FROM restore_runs WHERE result IN ('passed', 'limited')"
            " AND phase_timings ? 'restoring' ORDER BY finished_at DESC NULLS LAST LIMIT %s",
            (limit,),
        )
        return [row["phase_timings"] for row in cur.fetchall() if isinstance(row["phase_timings"], dict)]
