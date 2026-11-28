"""Scheduled jobs (PVE, PBS) and the PBS task history (app.services.job_inventory)."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from app.db_core import connect


def replace_scheduled_jobs(
    owner: tuple[str, int], jobs: list[dict[str, Any]], kinds: Collection[str] | None = None
) -> None:
    """The jobs of one owner ("cluster" or "pbs", id), replaced as listed.
    `kinds` limits it to those kinds: the rest stays (an endpoint that could
    not be read must not wipe what was stored)."""
    owner_kind, owner_id = owner
    with connect() as conn, conn.cursor() as cur:
        if kinds is None:
            cur.execute("DELETE FROM scheduled_jobs WHERE owner_kind = %s AND owner_id = %s", (owner_kind, owner_id))
        else:
            cur.execute(
                "DELETE FROM scheduled_jobs WHERE owner_kind = %s AND owner_id = %s AND kind = ANY(%s)",
                (owner_kind, owner_id, list(kinds)),
            )
        cur.executemany(
            """
            INSERT INTO scheduled_jobs
                (owner_kind, owner_id, kind, job_id, store, ns, storage, node, schedule, enabled, comment, vmids, raw)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            [
                (
                    owner_kind,
                    owner_id,
                    job["kind"],
                    job["job_id"],
                    job.get("store") or "",
                    job.get("ns") or "",
                    job.get("storage") or "",
                    job.get("node") or "",
                    job.get("schedule") or "",
                    bool(job.get("enabled", True)),
                    job.get("comment") or "",
                    list(job.get("vmids") or []),
                    Jsonb(job.get("raw") or {}),
                )
                for job in jobs
                if kinds is None or job["kind"] in kinds
            ],
        )
        conn.commit()


def _topology_pbs_ids(cluster_id: int) -> set[int]:
    """The PBS that feed the cluster's diagram: its own connections, the
    ones behind each box and those running a sync job drawn in it."""
    from app.services import topology_store

    topology = topology_store.load(cluster_id)
    ids = {g["conn_id"] for column in topology.get("columns", []) for g in column if g.get("conn_id")}
    for edge in topology.get("edges", []):
        ids.update(i for i in (edge.get("pbs_id"), edge.get("to_conn_id")) if i)
    return ids


def list_scheduled_jobs(cluster_id: int) -> list[dict[str, Any]]:
    """The cluster's PVE backup jobs and the jobs of every PBS in its
    topology (not only the ones registered for this cluster)."""
    pbs_ids = sorted(_topology_pbs_ids(cluster_id))
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM scheduled_jobs
            WHERE (owner_kind = 'cluster' AND owner_id = %s) OR (owner_kind = 'pbs' AND owner_id = ANY(%s))
            ORDER BY owner_kind, owner_id, kind, job_id
            """,
            (cluster_id, pbs_ids),
        )
        return list(cur.fetchall())


def upsert_pbs_tasks(pbs_id: int, tasks: list[dict[str, Any]]) -> None:
    """Tasks of a PBS; one seen running is updated when it has ended."""
    with connect() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO pbs_task_history
                (pbs_id, upid, kind, store, ns, grp, started_at, ended_at, ok, task_user)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (pbs_id, upid) DO UPDATE SET ended_at = EXCLUDED.ended_at, ok = EXCLUDED.ok
            """,
            [
                (
                    pbs_id,
                    t["upid"],
                    t["kind"],
                    t.get("store") or "",
                    t.get("ns") or "",
                    t.get("group") or "",
                    t["started"],
                    t.get("ended"),
                    t.get("ok"),
                    t.get("user") or "",
                )
                for t in tasks
            ],
        )
        conn.commit()


def list_pbs_tasks(pbs_ids: list[int], since: datetime) -> list[dict[str, Any]]:
    if not pbs_ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT pbs_id, upid, kind, store, ns, grp AS "group", started_at AS started, ended_at AS ended,
                   ok, task_user AS "user"
            FROM pbs_task_history
            WHERE pbs_id = ANY(%s) AND started_at >= %s
            ORDER BY started_at, upid
            """,
            (pbs_ids, since),
        )
        return list(cur.fetchall())


def last_pbs_task_start(pbs_id: int) -> datetime | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT max(started_at) AS latest FROM pbs_task_history WHERE pbs_id = %s", (pbs_id,))
        row = cur.fetchone()
        return row["latest"] if row else None


def prune_pbs_tasks(older_than: datetime) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM pbs_task_history WHERE started_at < %s", (older_than,))
        conn.commit()


def oldest_unfinished_pbs_task_start(pbs_id: int, not_before: datetime) -> datetime | None:
    """Start of the oldest stored task without an end (not before `not_before`)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT min(started_at) AS oldest FROM pbs_task_history"
            " WHERE pbs_id = %s AND ended_at IS NULL AND started_at >= %s",
            (pbs_id, not_before),
        )
        row = cur.fetchone()
        return row["oldest"] if row else None
