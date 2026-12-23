"""Scheduled jobs (PVE, PBS) and the PBS task history (app.services.job_inventory)."""

from __future__ import annotations

import time as _time
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.config import DATABASE_URL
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
    topology (not only the ones registered for this cluster). Backup Sentinel's own note verify job
    (`job_tidy.note_id`: no schedule, never runs) is no job to show or plan around and is left out."""
    pbs_ids = sorted(_topology_pbs_ids(cluster_id))
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM scheduled_jobs
            WHERE ((owner_kind = 'cluster' AND owner_id = %s) OR (owner_kind = 'pbs' AND owner_id = ANY(%s)))
              AND NOT (owner_kind = 'pbs' AND kind = 'verify' AND job_id LIKE 'bs-vfy-%%')
            ORDER BY owner_kind, owner_id, kind, job_id
            """,
            (cluster_id, pbs_ids),
        )
        return list(cur.fetchall())


def list_pbs_jobs(kind: str) -> list[dict[str, Any]]:
    """The stored job configurations of one kind (prune, verify, sync, gc) of every registered PBS, as the
    hourly job-config sync last read them (`owner_id` = the PBS connection)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM scheduled_jobs WHERE owner_kind = 'pbs' AND kind = %s ORDER BY owner_id, job_id", (kind,)
        )
        return list(cur.fetchall())


def upsert_pbs_tasks(pbs_id: int, tasks: list[dict[str, Any]]) -> None:
    """Tasks of a PBS; one seen running is updated when it has ended."""
    with connect() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO pbs_task_history
                (pbs_id, upid, kind, store, ns, grp, started_at, ended_at, ok, task_user, job_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (pbs_id, upid) DO UPDATE SET ended_at = EXCLUDED.ended_at, ok = EXCLUDED.ok,
                job_id = EXCLUDED.job_id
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
                    t.get("job_id") or "",  # stage 4: the sync job a `syncjob` ran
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
                   ok, task_user AS "user", job_id
            FROM pbs_task_history
            WHERE pbs_id = ANY(%s) AND started_at >= %s
            ORDER BY started_at, upid
            """,
            (pbs_ids, since),
        )
        return list(cur.fetchall())


def list_prune_job_runs(pbs_ids: list[int], since: datetime) -> list[dict[str, Any]]:
    """The finished prune JOB runs (kind prune, no group: a `prunejob` names the store only) started at or after
    `since` - the emergency push's only question to the task history (not every task of 28 days)."""
    if not pbs_ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT pbs_id, upid, kind, store, ns, grp AS "group", started_at AS started, ended_at AS ended,
                   ok, task_user AS "user"
            FROM pbs_task_history
            WHERE pbs_id = ANY(%s) AND started_at >= %s AND kind = 'prune' AND coalesce(grp, '') = ''
                  AND ended_at IS NOT NULL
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


def list_collision_events(cluster_id: int, since: datetime) -> list[dict[str, Any]]:
    """The cluster's backup runs since `since` for the collision check; the
    node is the guest's current one (events store none)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.vmid, v.node_name AS node, be.started_at AS started, be.finished_at AS finished,
                   COALESCE(be.storages, '{}') AS storages
            FROM backup_events be JOIN vms v ON v.id = be.vm_id
            WHERE v.cluster_id = %s AND be.started_at >= %s
            ORDER BY be.started_at
            """,
            (cluster_id, since),
        )
        return list(cur.fetchall())


def pbs_connection_labels(pbs_ids: Collection[int]) -> dict[int, dict[str, str]]:
    """{id: {name, api_url}} of the given PBS connections."""
    if not pbs_ids:
        return {}
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, name, api_url FROM pbs_connections WHERE id = ANY(%s)", (list(pbs_ids),))
        return {row["id"]: {"name": row["name"], "api_url": row["api_url"]} for row in cur.fetchall()}


# --- Conductor settings (app.services.conductor.settings) -------------------

_CLUSTER_FIELDS = {
    "mode", "start_time", "night_end", "weekly_day", "default_storage", "default_offsite_route", "default_fleecing",
    "active_since", "hourly_start", "hourly_end",  # stage 3
    "night_judged_for", "hourly_judged_for",  # the backup day / day already judged for missed backups
    "no_return_at", "no_return_by",  # the hand-back closed for good (cluster_takeover.no_return)
}  # fmt: skip
_CLUSTER_DEFAULTS: dict[str, Any] = {
    "mode": "off",
    "start_time": None,  # None = inherit (app.services.conductor.settings): the chain gives the value
    "night_end": None,
    "weekly_day": None,
    "hourly_start": None,  # stage 3 (D1): None = the built-in 07:00-19:00
    "hourly_end": None,
    "default_storage": None,
    "default_offsite_route": None,
    "default_fleecing": "",
}
# backup_policy_override is monitoring's expected kind of the guest (daily / weekly / none, NULL = as
# the jobs say): the cadence and "no backup" of the conductor settings write it along.
_GUEST_FIELDS = {
    "c_backup",
    "c_storage",
    "c_cadence",
    "c_offsite",
    "c_route_id",
    "c_fleecing",
    "c_retention",
    "c_retention_offsite",
    "backup_policy_override",
    "c_hourly_every",  # stage 3 (D1/D2)
    "c_hourly_nightly",
}
_GUEST_JSON = {"c_retention", "c_retention_offsite"}
_DATASTORE_FIELDS = {
    "mode",
    "slow",
    "gc_interval_days",
    "verify_recheck_days",
    "verify_every_days",
    "verify_read_threads",
    "active_since",
    "gc_requested_at",
}
_DATASTORE_DEFAULTS: dict[str, Any] = {
    "mode": "off",
    "slow": False,
    "gc_interval_days": None,
    "verify_recheck_days": None,
    "verify_every_days": None,
    "verify_read_threads": None,
    "gc_requested_at": None,
}
_ROUTE_KEYS = ("src_host", "src_store", "src_ns", "dst_host", "dst_store", "dst_ns")
_ROUTE_FIELDS = {*_ROUTE_KEYS, "remote_name", "windows", "cycle_start", "rate_in"}
_ROUTE_JSON = {"windows", "cycle_start"}


def _checked(fields: dict[str, Any], allowed: Collection[str]) -> None:
    unknown = set(fields) - set(allowed)
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(sorted(unknown))}")


def _wrap(fields: dict[str, Any], json_fields: Collection[str]) -> dict[str, Any]:
    return {k: (Jsonb(v) if k in json_fields and v is not None else v) for k, v in fields.items()}


def _upsert(table: str, key: dict[str, Any], fields: dict[str, Any]) -> None:
    """INSERT … ON CONFLICT on `key`; only the columns named in `fields` are
    touched (column names come from the callers' fixed allow-lists). A table
    with `dry_run_since` gets it in the same statement whenever `mode` is set:
    the moment the switch went to dry run, kept while it stays, cleared when it leaves."""
    columns = [*key, *fields]
    values = ", ".join(["%s"] * len(columns))
    params = [*key.values(), *fields.values()]
    updates = [f"{c} = EXCLUDED.{c}" for c in fields]
    if "mode" in fields and table == "conductor_datastore" and "active_since" not in fields:
        columns.append("active_since")
        values += ", CASE WHEN %s = 'active' THEN now() END"
        params.append(fields["mode"])
        updates.append(
            "active_since = CASE WHEN EXCLUDED.mode = 'active' THEN COALESCE(conductor_datastore.active_since, now())"
            " END"
        )
    if "mode" in fields and table in ("conductor_cluster", "conductor_datastore"):
        columns.append("dry_run_since")
        values += ", CASE WHEN %s = 'dry_run' THEN now() END"
        params.append(fields["mode"])
        updates.append(
            f"dry_run_since = CASE WHEN EXCLUDED.mode = 'dry_run' THEN COALESCE({table}.dry_run_since, now()) END"
        )
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({values}) "
    if updates:
        sql += f"ON CONFLICT ({', '.join(key)}) DO UPDATE SET " + ", ".join(updates)
    else:
        sql += f"ON CONFLICT ({', '.join(key)}) DO NOTHING"
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(sql, params)
        conn.commit()


def list_cluster_guests(cluster_id: int) -> list[dict[str, Any]]:
    """The cluster's guests (id, vmid, name, node_name, guest_type, is_template, backup_kind, missing_since and
    `gone`: no longer in PVE by `db_clusters.gone_sql`), one query."""
    from app.db_clusters import gone_sql

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT v.id, v.vmid, v.name, v.node_name, v.guest_type, v.is_template, v.backup_kind, v.missing_since,"  # nosec B608
            f" {gone_sql('v')} AS gone FROM vms v WHERE v.cluster_id = %s ORDER BY v.vmid",
            (cluster_id,),
        )
        return [dict(row) for row in cur.fetchall()]


def set_guest_nodes(cluster_id: int, nodes: Mapping[int, str]) -> None:
    """The node each of these guests (vmid) is on now, as PVE just said: a guest moved to another node is planned
    there from the next tick on, not only after the next inventory sync. Only nodes the cluster has are taken."""
    if not nodes:
        return
    with connect() as conn, conn.cursor() as cur:
        for vmid, node in nodes.items():
            cur.execute(
                "UPDATE vms SET node_name = %s WHERE cluster_id = %s AND vmid = %s AND node_name <> %s"
                " AND EXISTS (SELECT 1 FROM nodes n WHERE n.cluster_id = %s AND n.name = %s)",
                (node, cluster_id, vmid, node, cluster_id, node),
            )
        conn.commit()


def get_conductor_cluster(cluster_id: int) -> dict[str, Any]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_cluster WHERE cluster_id = %s", (cluster_id,))
        row = cur.fetchone()
    return dict(row) if row else {"cluster_id": cluster_id, **_CLUSTER_DEFAULTS}


def has_conductor_cluster(cluster_id: int) -> bool:
    """Whether the cluster has settings of its own stored (else get_conductor_cluster gives the defaults)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM conductor_cluster WHERE cluster_id = %s", (cluster_id,))
        return cur.fetchone() is not None


def set_conductor_cluster(cluster_id: int, **fields: Any) -> None:
    _checked(fields, _CLUSTER_FIELDS)
    _upsert("conductor_cluster", {"cluster_id": cluster_id}, fields)


def get_conductor_node_fleecing(cluster_id: int) -> dict[str, str | None]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT n.name, cn.fleecing FROM conductor_node cn JOIN nodes n ON n.id = cn.node_id"
            " WHERE n.cluster_id = %s",
            (cluster_id,),
        )
        return {row["name"]: row["fleecing"] for row in cur.fetchall()}


def set_conductor_node(node_id: int, fleecing: str | None) -> None:
    _upsert("conductor_node", {"node_id": node_id}, {"fleecing": fleecing})


def upsert_guest_conductor(vm_id: int, **fields: Any) -> None:
    """Sets the guest's c_* fields; creates the policy row with the defaults
    of update_vm_restore_class when the guest has none."""
    _checked(fields, _GUEST_FIELDS)
    columns = list(fields)
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            "INSERT INTO vm_policies (vm_id, owner_name, criticality, restore_interval_days, restore_required,"
            f" rpo_hours, notes{''.join(', ' + c for c in columns)})"
            f" VALUES (%s, 'unassigned', 'medium', NULL, TRUE, 24, ''{', %s' * len(columns)})"
            " ON CONFLICT (vm_id) DO "
            + ("UPDATE SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in columns) if columns else "NOTHING"),
            [vm_id, *_wrap(fields, _GUEST_JSON).values()],
        )
        conn.commit()


def list_guest_conductor(cluster_id: int) -> dict[int, dict[str, Any]]:
    """vmid → the c_* fields of the cluster's guests that have a policy row."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT v.vmid, p.c_backup, p.c_storage, p.c_cadence, p.c_offsite, p.c_route_id, p.c_fleecing,"
            " p.c_retention, p.c_retention_offsite, p.backup_policy_override, p.c_hourly_every, p.c_hourly_nightly"
            " FROM vm_policies p JOIN vms v ON v.id = p.vm_id"
            " WHERE v.cluster_id = %s",
            (cluster_id,),
        )
        return {row.pop("vmid"): dict(row) for row in cur.fetchall()}


def get_guest_conductor(vm_id: int) -> dict[str, Any] | None:
    """One guest's c_* fields and monitoring override, None when it has no policy row."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT c_backup, c_storage, c_cadence, c_offsite, c_route_id, c_fleecing, c_retention, c_retention_offsite,"
            " backup_policy_override, c_hourly_every, c_hourly_nightly FROM vm_policies WHERE vm_id = %s",
            (vm_id,),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def datastore_defaults(pbs_host: str, store: str) -> dict[str, Any]:
    return {"pbs_host": pbs_host, "store": store, **_DATASTORE_DEFAULTS}


def get_conductor_datastore(pbs_host: str, store: str) -> dict[str, Any]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_datastore WHERE pbs_host = %s AND store = %s", (pbs_host, store))
        row = cur.fetchone()
    return dict(row) if row else datastore_defaults(pbs_host, store)


def set_conductor_datastore(pbs_host: str, store: str, **fields: Any) -> None:
    _checked(fields, _DATASTORE_FIELDS)
    _upsert("conductor_datastore", {"pbs_host": pbs_host, "store": store}, fields)


def list_conductor_datastores() -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_datastore ORDER BY pbs_host, store")
        return [dict(row) for row in cur.fetchall()]


def get_conductor_namespace(pbs_host: str, store: str, ns: str) -> dict[str, Any] | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_namespace WHERE pbs_host = %s AND store = %s AND ns = %s", (pbs_host, store, ns)
        )
        row = cur.fetchone()
    return dict(row) if row else None


def set_conductor_namespace(
    pbs_host: str,
    store: str,
    ns: str,
    retention_daily: dict | None,
    retention_weekly: dict | None,
    *,
    no_prune: bool | None = None,
) -> None:
    """A namespace's retention rows; `no_prune` (None = leave as stored) is the explicit "do not prune"."""
    fields: dict[str, Any] = {"retention_daily": retention_daily, "retention_weekly": retention_weekly}
    if no_prune is not None:
        fields["no_prune"] = bool(no_prune)
    _upsert(
        "conductor_namespace",
        {"pbs_host": pbs_host, "store": store, "ns": ns},
        _wrap(fields, {"retention_daily", "retention_weekly"}),
    )


def list_conductor_routes() -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_route ORDER BY id")
        return [dict(row) for row in cur.fetchall()]


def upsert_conductor_route(**fields: Any) -> int:
    """Creates the route src → dst or updates the other fields of the existing
    one (the unique key is the six src_*/dst_* fields); returns its id."""
    _checked(fields, _ROUTE_FIELDS)
    missing = [k for k in _ROUTE_KEYS if k not in fields]
    if missing:
        raise ValueError(f"missing field(s): {', '.join(missing)}")
    values = _wrap(fields, _ROUTE_JSON)
    columns = list(values)
    updates = [c for c in columns if c not in _ROUTE_KEYS]
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            f"INSERT INTO conductor_route ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})"
            f" ON CONFLICT ({', '.join(_ROUTE_KEYS)}) DO UPDATE SET "
            + (", ".join(f"{c} = EXCLUDED.{c}" for c in updates) if updates else "src_host = EXCLUDED.src_host")
            + " RETURNING id",
            list(values.values()),
        )
        route_id = cur.fetchone()["id"]
        conn.commit()
    return route_id


def update_conductor_route(route_id: int, **fields: Any) -> None:
    _checked(fields, _ROUTE_FIELDS)
    if not fields:
        return
    values = _wrap(fields, _ROUTE_JSON)
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            "UPDATE conductor_route SET " + ", ".join(f"{c} = %s" for c in values) + " WHERE id = %s",  # nosec B608
            [*values.values(), route_id],
        )
        conn.commit()


_PBS_JSON = {"retention_daily", "retention_weekly", "retention_offsite"}
_PBS_FIELDS = {
    "pulls_per_direction",
    "pulls_per_link",
    "line_mbit",
    "gc_interval_days",
    "verify_recheck_days",
    "verify_every_days",
    *_PBS_JSON,
}
_PBS_DEFAULTS: dict[str, Any] = dict.fromkeys(sorted(_PBS_FIELDS))  # every value empty = inherit


def pbs_defaults(pbs_host: str) -> dict[str, Any]:
    """A PBS without a stored row: every value empty (inherit)."""
    return {"pbs_host": pbs_host, **_PBS_DEFAULTS}


def get_conductor_pbs(pbs_host: str) -> dict[str, Any]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_pbs WHERE pbs_host = %s", (pbs_host,))
        row = cur.fetchone()
    return dict(row) if row else pbs_defaults(pbs_host)


def set_conductor_pbs(pbs_host: str, **fields: Any) -> None:
    """The PBS's own values (None = inherit); fields not named stay."""
    _checked(fields, _PBS_FIELDS)
    _upsert("conductor_pbs", {"pbs_host": pbs_host}, _wrap(fields, _PBS_JSON))


def list_conductor_namespaces() -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_namespace ORDER BY pbs_host, store, ns")
        return [dict(row) for row in cur.fetchall()]


def list_conductor_clusters() -> list[dict[str, Any]]:
    """The stored conductor settings of every cluster (clusters without a row are off)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_cluster ORDER BY cluster_id")
        return [dict(row) for row in cur.fetchall()]


def list_conductor_pbs() -> dict[str, dict[str, Any]]:
    """pbs_host -> the stored row, for every PBS that has one."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_pbs")
        return {row["pbs_host"]: dict(row) for row in cur.fetchall()}


def conductor_dry_run_active() -> bool:
    """Whether any cluster or datastore is in dry-run mode (two index-free
    lookups on small tables: asked on every page and every minute)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM conductor_cluster WHERE mode = 'dry_run')"
            " OR EXISTS (SELECT 1 FROM conductor_datastore WHERE mode = 'dry_run') AS active"
        )
        return bool(cur.fetchone()["active"])


def conductor_active() -> bool:
    """Whether any datastore or (stage 3) any cluster is in mode `active` (Backup Sentinel conducts it)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM conductor_datastore WHERE mode = 'active')"
            " OR EXISTS (SELECT 1 FROM conductor_cluster WHERE mode = 'active') AS active"
        )
        return bool(cur.fetchone()["active"])


class AdvisoryLock:
    """A session-level advisory lock tried on a connection of its own."""

    def __init__(self, conn: psycopg.Connection, acquired: bool) -> None:
        self._conn = conn
        self.acquired = acquired

    def alive(self) -> bool:
        """Whether the connection that holds the lock still answers (a lost
        connection has released the lock: another tick may run meanwhile)."""
        if not self.acquired or self._conn.closed:
            return False
        try:
            self._conn.execute("SELECT 1")
        except psycopg.Error:
            return False
        return True


@contextmanager
def advisory_lock(lock_id: int, wait: float = 0.0) -> Iterator[AdvisoryLock]:
    """Try a session-level advisory lock and hold it for the block; the
    yielded lock tells whether it was acquired and whether it is still held.
    With `wait` (seconds) it is tried again every 0.2 s until then.
    It lives on a connection of its own, outside the pool: closing that
    connection on the way out releases the lock even when the unlock fails,
    so a pooled connection can never keep it held."""
    with psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=10) as conn:
        deadline = _time.monotonic() + max(0.0, wait)
        while True:
            acquired = bool(conn.execute("SELECT pg_try_advisory_lock(%s)", (lock_id,)).fetchone()[0])
            if acquired or _time.monotonic() >= deadline:
                break
            _time.sleep(0.2)
        try:
            yield AdvisoryLock(conn, acquired)
        finally:
            if acquired and not conn.closed:
                try:
                    conn.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
                except psycopg.Error:
                    pass  # the connection closes below: that releases it as well


@contextmanager
def try_named_lock(name: str, key: str) -> Iterator[bool]:
    """Try the session-level advisory lock (hashtext(name), hashtext(key)) once and hold it for the block;
    yields whether it was acquired. Like `advisory_lock` on a connection of its own, outside the pool: closing
    it releases the lock even when the unlock fails."""
    with psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=10) as conn:
        got = bool(conn.execute("SELECT pg_try_advisory_lock(hashtext(%s), hashtext(%s))", (name, key)).fetchone()[0])
        try:
            yield got
        finally:
            if got and not conn.closed:
                try:
                    conn.execute("SELECT pg_advisory_unlock(hashtext(%s), hashtext(%s))", (name, key))
                except psycopg.Error:
                    pass  # the connection closes below: that releases it as well


# --- What Backup Sentinel started itself, the switches and the takeover (stage 2) ---

_TASK_JSON = {"keep"}


def record_own_task(
    *,
    pbs_host: str,
    store: str,
    ns: str = "",
    grp: str = "",
    kind: str,
    upid: str = "",
    started_at: datetime,
    ended_at: datetime | None = None,
    ok: bool | None = None,
    detail: str = "",
    snapshot_time: datetime | None = None,
    keep: dict[str, Any] | None = None,
    pbs_connection_id: int | None = None,
    src_host: str = "",
    src_store: str = "",
    src_ns: str = "",
    route_id: int | None = None,
    job_id: str = "",
) -> int:
    """Remember a task Backup Sentinel started on a PBS; returns its id. The UPID is unique when not empty.
    `route_id`, `job_id` (stage 4): an own pull's route and the slot job that ran it.
    `pbs_connection_id`: the registration that started it (status and abort go through the same one).
    `src_*`: a protect/unprotect's source namespace - which source snapshot the protection follows."""
    fields = _wrap(
        {
            "pbs_host": pbs_host,
            "store": store,
            "ns": ns,
            "grp": grp,
            "kind": kind,
            "upid": upid,
            "started_at": started_at,
            "ended_at": ended_at,
            "ok": ok,
            "detail": detail,
            "snapshot_time": snapshot_time,
            "keep": keep,
            "pbs_connection_id": pbs_connection_id,
            "src_host": src_host,
            "src_store": src_store,
            "src_ns": src_ns,
            # --- stage 4: offsite --- (only when given: every other own task is written as before migration 36)
            **({"route_id": route_id} if route_id is not None else {}),
            **({"job_id": job_id} if job_id else {}),
            # --- end stage 4 ---
        },
        _TASK_JSON,
    )
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            f"INSERT INTO conductor_tasks ({', '.join(fields)}) VALUES ({', '.join(['%s'] * len(fields))}) RETURNING id",  # nosec B608
            list(fields.values()),
        )
        task_id = cur.fetchone()["id"]
        conn.commit()
    return int(task_id)


def finish_own_task(task_id: int, *, ended_at: datetime, ok: bool | None, detail: str = "") -> None:
    """End an own task: ok True/False, or None when its result is unknown (lost, aborted)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_tasks SET ended_at = %s, ok = %s, detail = %s WHERE id = %s",
            (ended_at, ok, detail, task_id),
        )
        conn.commit()


def note_own_task_log(task_id: int, excerpt: str | None, group_snapshots: list[int] | None = None) -> None:
    """Keep what an own task's log says about its failure (`excerpt`, None: nothing) and, for a failed verify, the
    backup times (epoch seconds) of its group as PBS listed them after it (None: not read). Only given values."""
    sets, values = [], []
    if excerpt is not None:
        sets.append("log_excerpt = %s")
        values.append(excerpt)
    if group_snapshots is not None:
        sets.append("group_snapshots = %s")
        values.append(Jsonb(sorted(int(v) for v in group_snapshots)))
    if not sets:
        return
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(f"UPDATE conductor_tasks SET {', '.join(sets)} WHERE id = %s", (*values, task_id))  # nosec B608
        conn.commit()


def note_pull_fetched(task_id: int, fetched: list[dict[str, Any]]) -> None:
    """What an ended own pull fetched, volume by volume (`pbs.pull_fetched`; [] = its log names none)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_tasks SET pull_fetched = %s WHERE id = %s", (Jsonb(list(fetched)), task_id))
        conn.commit()


def note_backup_bytes(task_id: int, transferred: int) -> None:
    """What an ended own backup transferred, as its vzdump log counted it (`vzdump_log.transferred_bytes`)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_tasks SET backup_bytes = %s WHERE id = %s", (int(transferred), task_id))
        conn.commit()


def note_gc_result(task_id: int, removed: int, pending: int) -> None:
    """What an ended own GC freed, as PBS counted it: bytes removed and bytes pending (`pbs.fetch_gc_result`)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_tasks SET gc_removed_bytes = %s, gc_pending_bytes = %s WHERE id = %s",
            (int(removed), int(pending), task_id),
        )
        conn.commit()


def gcs_without_result(since: datetime, limit: int) -> list[dict[str, Any]]:
    """Own GCs that ended successfully, started at or after `since`, whose result was not read: the newest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, upid, pbs_host, store, pbs_connection_id FROM conductor_tasks WHERE kind = 'gc'"
            " AND upid IS NOT NULL AND upid <> '' AND ended_at IS NOT NULL AND ok IS TRUE"
            " AND gc_removed_bytes IS NULL AND started_at >= %s ORDER BY id DESC LIMIT %s",
            (since, limit),
        )
        return [dict(row) for row in cur.fetchall()]


def pulls_without_fetched(since: datetime, limit: int) -> list[dict[str, Any]]:
    """Ended own pulls of one group started at or after `since` whose log was not read for what they fetched:
    the newest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, upid, pbs_host, pbs_connection_id FROM conductor_tasks WHERE kind = 'sync' AND grp <> ''"
            " AND upid IS NOT NULL AND upid <> '' AND ended_at IS NOT NULL AND pull_fetched IS NULL"
            " AND started_at >= %s ORDER BY id DESC LIMIT %s",
            (since, limit),
        )
        return [dict(row) for row in cur.fetchall()]


def pulls_fetched_before(
    pbs_host: str, store: str, ns: str, group: str, since: datetime, before_id: int
) -> list[dict[str, Any]]:
    """{"started_at", "pull_fetched"} of the ended own pulls into this group before task `before_id`, started at
    or after `since`, oldest first: what a running pull finds at its target."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT started_at, pull_fetched FROM conductor_tasks WHERE kind = 'sync' AND pbs_host = %s"
            " AND store = %s AND COALESCE(ns, '') = %s AND grp = %s AND id < %s AND ended_at IS NOT NULL"
            " AND pull_fetched IS NOT NULL AND started_at >= %s ORDER BY id",
            (pbs_host, store, ns or "", group, before_id, since),
        )
        return [dict(row) for row in cur.fetchall()]


def get_own_task(task_id: int) -> dict[str, Any] | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_tasks WHERE id = %s", (task_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def note_own_task_estimate(task_id: int, est_bytes: int | None, est_bps: int | None = None) -> None:
    """What the estimate of an own verify or pull assumed: the bytes to read or move and, for a pull, its share
    of the line (`estimates` learns the pace from it when the task has ended)."""
    if not est_bytes:
        return
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_tasks SET est_bytes = %s, est_bps = %s WHERE id = %s", (est_bytes, est_bps, task_id)
        )
        conn.commit()


def list_own_tasks(since: datetime) -> list[dict[str, Any]]:
    """Own tasks started at or after `since`, plus every one still open."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_tasks WHERE started_at >= %s OR ended_at IS NULL ORDER BY id",
            (since,),
        )
        return [dict(row) for row in cur.fetchall()]


_OWN_TASK_COLUMNS = (
    "id, pbs_host, store, ns, grp, kind, upid, started_at, ended_at, ok, detail, snapshot_time, cluster_id, log_excerpt,"
    " src_host, src_store, src_ns, route_id,"  # a running pull's end: its source snapshot's disks, its route's windows
    " gc_removed_bytes, gc_pending_bytes,"  # what an ended GC freed
    " backup_bytes,"  # what an ended own backup transferred (NULL: its log was not read or names none)
    " verify_result, verify_data,"  # what an ended verify read, volume by volume (NULL: its log was not read)
    # what an ended pull fetched, all volumes together (NULL: its log was not read)
    " CASE WHEN pull_fetched IS NULL THEN NULL ELSE (SELECT COALESCE(SUM((e->>'bytes')::bigint), 0)"
    " FROM jsonb_array_elements(pull_fetched) e) END AS pull_bytes"
)


def list_own_tasks_for_stores(stores: Collection[tuple[str, str]], since: datetime) -> list[dict[str, Any]]:
    """Own tasks on the given (pbs_host, store)s that the timeline from `since` shows: started at or
    after it, ended at or after it, or still open. Filtered in SQL; explicit columns."""
    if not stores:
        return []
    hosts, names = zip(*sorted(stores), strict=True)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_OWN_TASK_COLUMNS} FROM conductor_tasks"  # nosec B608
            " WHERE (pbs_host, store) IN (SELECT * FROM unnest(%s::text[], %s::text[]))"
            " AND (started_at >= %s OR ended_at IS NULL OR ended_at >= %s) ORDER BY id",
            (list(hosts), list(names), since, since),
        )
        return [dict(row) for row in cur.fetchall()]


def list_own_tasks_by_ids(ids: Collection[int]) -> list[dict[str, Any]]:
    """The own tasks with these ids, whenever they ran (the tasks of the decisions a table shows)."""
    if not ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(f"SELECT {_OWN_TASK_COLUMNS} FROM conductor_tasks WHERE id = ANY(%s) ORDER BY id", (sorted(ids),))  # nosec B608
        return [dict(row) for row in cur.fetchall()]


def own_tasks_exist(stores: Collection[tuple[str, str]], since: datetime) -> bool:
    """Whether Backup Sentinel started a task on one of the given (pbs_host, store)s at or after `since`."""
    if not stores:
        return False
    hosts, names = zip(*sorted(stores), strict=True)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM conductor_tasks"
            " WHERE (pbs_host, store) IN (SELECT * FROM unnest(%s::text[], %s::text[])) AND started_at >= %s LIMIT 1)"
            " AS found",
            (list(hosts), list(names), since),
        )
        return bool(cur.fetchone()["found"])


def note_own_task_snapshots(task_id: int, count: int | None) -> None:
    """How many snapshots an own verify checks, counted once at its start (`planner.verify_count`)."""
    if not count:
        return
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_tasks SET est_snapshots = %s WHERE id = %s", (count, task_id))
        conn.commit()


def own_task_snapshots(upid: str) -> int | None:
    """What `note_own_task_snapshots` stored for the own task with this UPID; None: not ours, or not known."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT est_snapshots FROM conductor_tasks WHERE upid = %s ORDER BY id DESC LIMIT 1", (upid,))
        row = cur.fetchone()
    return int(row["est_snapshots"]) if row and row["est_snapshots"] else None


def note_own_task_verify_result(task_id: int, result: Mapping[str, Any]) -> None:
    """What an ended own verify read, volume by volume (`pbs.verify_result` plus "sizes"); {} = read, none."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_tasks SET verify_result = %s WHERE id = %s", (Jsonb(dict(result)), task_id))
        conn.commit()


def verifies_without_result(since: datetime, limit: int) -> list[dict[str, Any]]:
    """Ended own verifies of one group started at or after `since` whose log was not read for what they read
    volume by volume: the newest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, upid, pbs_host, pbs_connection_id, store, ns, grp FROM conductor_tasks"
            " WHERE kind = 'verify' AND grp <> '' AND upid IS NOT NULL AND upid <> '' AND ended_at IS NOT NULL"
            " AND ok IS NOT NULL AND verify_result IS NULL AND started_at >= %s ORDER BY id DESC LIMIT %s",
            (since, limit),
        )
        return [dict(row) for row in cur.fetchall()]


def note_own_task_verify_data(task_id: int, data: Mapping[str, int]) -> None:
    """What an own verify read per archive of its first snapshot (`pbs.verify_data`); {} = read, none found."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_tasks SET verify_data = %s WHERE id = %s",
            (Jsonb({str(k): int(v) for k, v in data.items()}), task_id),
        )
        conn.commit()


def verify_before_data(task_id: int) -> dict[str, int] | None:
    """What `note_own_task_verify_data` stored for this own task; None: nothing stored."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT verify_data FROM conductor_tasks WHERE id = %s", (task_id,))
        row = cur.fetchone()
    return row["verify_data"] if row else None


def verify_before(upid: str) -> dict[str, Any] | None:
    """The last own verify of the same group that ended OK before the own verify with this UPID:
    {"id", "upid", "data" ({archive: bytes}, None: not read yet)}. None: not ours, or none before it."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT p.id, p.upid, p.verify_data AS data
            FROM conductor_tasks c
            JOIN conductor_tasks p
              ON p.kind = 'verify' AND p.pbs_host = c.pbs_host AND p.store = c.store AND p.ns = c.ns
             AND p.grp = c.grp AND p.ok IS TRUE AND p.id < c.id AND p.upid <> ''
            WHERE c.upid = %s AND c.kind = 'verify' AND c.grp <> ''
            ORDER BY p.id DESC LIMIT 1
            """,
            (upid,),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def own_upids(since: datetime) -> set[str]:
    """The UPIDs of own tasks started at or after `since`, plus those of every one still open
    (synchronous tasks have none). The same rows as `list_own_tasks`: one source."""
    return {row["upid"] for row in list_own_tasks(since) if row["upid"]}


def adopt_own_task(task_id: int, upid: str) -> None:
    """Give an own task of unknown outcome the UPID of the task observed for it (detail cleared)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_tasks SET upid = %s, detail = '' WHERE id = %s AND upid = ''", (upid, task_id))
        conn.commit()


def note_own_task(task_id: int, detail: str) -> None:
    """Set the detail of an own task without ending it (e.g. that an abort was sent)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_tasks SET detail = %s WHERE id = %s", (detail, task_id))
        conn.commit()


def trim_own_tasks(older_than: datetime) -> int:
    """Delete own tasks that started before `older_than` and have ended - except protect/unprotect (they are
    the provenance of Backup Sentinel's protections and are kept for good). Returns how many rows went."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM conductor_tasks WHERE started_at < %s AND ended_at IS NOT NULL"
            " AND kind NOT IN ('protect', 'unprotect')",
            (older_than,),
        )
        gone = cur.rowcount
        conn.commit()
    return int(gone or 0)


def list_own_protections() -> list[dict[str, Any]]:
    """Every own protect / unprotect that succeeded or whose outcome is unknown (not the refused ones),
    however old (a protection Backup Sentinel set years ago is still its own to take back), oldest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, pbs_host, store, ns, grp, snapshot_time, kind, ok, src_host, src_store, src_ns"
            " FROM conductor_tasks WHERE kind IN ('protect', 'unprotect') AND ok IS NOT FALSE"
            " AND ended_at IS NOT NULL AND snapshot_time IS NOT NULL ORDER BY id"
        )
        return [dict(row) for row in cur.fetchall()]


def open_own_tasks() -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_tasks WHERE ended_at IS NULL ORDER BY id")
        return [dict(row) for row in cur.fetchall()]


def set_switch(scope: str, key: str, state: str, until: datetime | None, by: str) -> None:
    """Set (or replace) a pause/stop/maintenance switch; scope `global` or `pbs`."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conductor_switches (scope, key, state, until, set_by, set_at)"
            " VALUES (%s, %s, %s, %s, %s, now())"
            " ON CONFLICT (scope, key) DO UPDATE SET state = EXCLUDED.state, until = EXCLUDED.until,"
            " set_by = EXCLUDED.set_by, set_at = EXCLUDED.set_at",
            (scope, key, state, until, by),
        )
        conn.commit()


def clear_switch(scope: str, key: str) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM conductor_switches WHERE scope = %s AND key = %s", (scope, key))
        conn.commit()


def list_switches() -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_switches ORDER BY scope, key")
        return [dict(row) for row in cur.fetchall()]


def remember_takeover(pbs_host: str, store: str, kind: str, job_id: str, original: dict[str, Any], at: datetime) -> int:
    """Remember what a takeover changed (the original schedule or job) so a hand-back restores exactly it."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conductor_takeover (pbs_host, store, kind, job_id, original, taken_at)"
            " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (pbs_host, store, kind, job_id, Jsonb(original), at),
        )
        takeover_id = cur.fetchone()["id"]
        conn.commit()
    return int(takeover_id)


def list_takeover(pbs_host: str, store: str, *, open_only: bool = True) -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            "SELECT * FROM conductor_takeover WHERE pbs_host = %s AND store = %s"  # nosec B608
            + (" AND restored_at IS NULL" if open_only else "")
            + " ORDER BY id",
            (pbs_host, store),
        )
        return [dict(row) for row in cur.fetchall()]


def list_open_takeovers() -> list[dict[str, Any]]:
    """Every takeover row not restored yet, of every datastore (one query for a page). The per-cluster rows of
    PVE's retention (`pve_retention`) and of a cluster's takeover (stage 3: `pve_backup_job`, `emergency_backup`)
    are not a datastore's: `list_pve_retention`, `list_cluster_takeover`."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_takeover WHERE restored_at IS NULL"
            " AND kind NOT IN ('pve_retention', 'pve_backup_job', 'emergency_backup')"
            " ORDER BY pbs_host, store, id"
        )
        return [dict(row) for row in cur.fetchall()]


PVE_RETENTION = "pve_retention"


def pve_object_key(kind: str, object_id: str) -> str:
    """The `job_id` of a pve_retention row: "storage:<id>" or "job:<id>"."""
    return f"{kind}:{object_id}"


def remember_pve_retention(
    cluster_id: int, kind: str, object_id: str, original: str | None, by: str, at: datetime, raw: Any = None
) -> tuple[int, bool]:
    """Remember a PVE storage's or backup job's original `prune-backups` (None: it had none) BEFORE Backup Sentinel
    switches it off: `original` in its canonical property-string form, `raw` as PVE answered it (a string for a
    storage, an object for a job). One open row per (cluster, object): when one is open already (Backup Sentinel switched it off
    before and a human switched it on again), its remembered value is REPLACED by this one - the value read just
    before this write, the one a human set last - and the one it replaces is kept as `previous_prune_backups`. A
    `keep-all=1` (Backup Sentinel's own value) never replaces a remembered one (the writer refuses such an object before
    it calls this anyway). Returns (row id, whether it was created now)."""
    if kind not in ("storage", "job"):
        raise ValueError(f"not a PVE object kind: {kind!r}")
    remembered = {
        "cluster_id": cluster_id,
        "object_kind": kind,
        "object_id": object_id,
        "prune_backups": original,
        "raw": raw,
        "by": by,
    }
    key = pve_object_key(kind, object_id)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conductor_takeover (pbs_host, store, kind, job_id, original, taken_at, cluster_id)"
            " VALUES ('', '', %s, %s, %s, %s, %s)"
            " ON CONFLICT (cluster_id, job_id) WHERE kind = 'pve_retention' AND restored_at IS NULL DO NOTHING"
            " RETURNING id",
            (PVE_RETENTION, key, Jsonb(remembered), at, cluster_id),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "SELECT id FROM conductor_takeover WHERE kind = %s AND cluster_id = %s AND job_id = %s"
                " AND restored_at IS NULL",
                (PVE_RETENTION, cluster_id, key),
            )
            existing = cur.fetchone()
            if str(original or "").replace(" ", "") != "keep-all=1":
                cur.execute(
                    "UPDATE conductor_takeover SET original = original"
                    " || jsonb_build_object('previous_prune_backups', original->'prune_backups')"
                    " || jsonb_build_object('prune_backups', %s::text, 'raw', %s::jsonb, 'by', %s::text)"
                    " WHERE id = %s",
                    (original, Jsonb(raw), by, existing["id"]),
                )
            conn.commit()
            return int(existing["id"]), False
        conn.commit()
    return int(row["id"]), True


def list_pve_retention(cluster_id: int | None = None, *, open_only: bool = True) -> list[dict[str, Any]]:
    """The pve_retention rows (of one cluster, or of all), oldest first."""
    query = "SELECT * FROM conductor_takeover WHERE kind = %s"
    args: list[Any] = [PVE_RETENTION]
    if cluster_id is not None:
        query += " AND cluster_id = %s"
        args.append(cluster_id)
    if open_only:
        query += " AND restored_at IS NULL"
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(query + " ORDER BY id", args)
        return [dict(row) for row in cur.fetchall()]


def get_takeover(takeover_id: int) -> dict[str, Any] | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_takeover WHERE id = %s", (takeover_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def set_pve_storage_prune(cluster_id: int, storage_id: str, text: str) -> None:
    """Store a PVE storage's retention as read back after Backup Sentinel's write (the sync replaces it later)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE pve_storages SET prune_backups = %s WHERE cluster_id = %s AND storage_id = %s",
            (text, cluster_id, storage_id),
        )
        conn.commit()


def set_backup_job_prune(cluster_id: int, job_id: str, text: str | None) -> None:
    """Store a PVE backup job's `prune-backups` as read back after Backup Sentinel's write (None: it has none) in its
    stored raw config."""
    with connect() as conn, conn.cursor() as cur:
        if text is None:
            cur.execute(
                "UPDATE scheduled_jobs SET raw = raw - 'prune-backups'"
                " WHERE owner_kind = 'cluster' AND owner_id = %s AND kind = 'backup' AND job_id = %s",
                (cluster_id, job_id),
            )
        else:
            cur.execute(
                "UPDATE scheduled_jobs SET raw = raw || jsonb_build_object('prune-backups', %s::text)"
                " WHERE owner_kind = 'cluster' AND owner_id = %s AND kind = 'backup' AND job_id = %s",
                (text, cluster_id, job_id),
            )
        conn.commit()


def update_takeover_original(takeover_id: int, original: dict[str, Any]) -> None:
    """Replace what a takeover row remembers (the job was read again before its write was retried)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_takeover SET original = %s WHERE id = %s", (Jsonb(original), takeover_id))
        conn.commit()


def mark_restored(takeover_id: int, at: datetime) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_takeover SET restored_at = %s WHERE id = %s", (at, takeover_id))
        conn.commit()


# --- What the conductor's observer reads (app.services.conductor.observer) ---


def list_pbs_snapshots(pbs_ids: Collection[int]) -> list[dict[str, Any]]:
    """The snapshots the last syncs listed on these PBS connections."""
    if not pbs_ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pbs_id, store, ns, backup_type, backup_id, backup_time, finished, verify_state, verify_upid,"
            " encrypted, verify_listed, protected, size_bytes FROM pbs_snapshots WHERE pbs_id = ANY(%s)",
            (list(pbs_ids),),
        )
        return list(cur.fetchall())


def list_unnamed_snapshots(pbs_ids: Collection[int]) -> list[dict[str, Any]]:
    """The finished snapshots the last syncs listed WITHOUT a comment (no guest name), newest first."""
    if not pbs_ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pbs_id, store, ns, backup_type, backup_id, backup_time FROM pbs_snapshots"
            " WHERE pbs_id = ANY(%s) AND finished AND guest_name IS NULL"
            " ORDER BY backup_time DESC, pbs_id, store, ns, backup_type, backup_id",
            (list(pbs_ids),),
        )
        return list(cur.fetchall())


def set_snapshot_guest_name(
    pbs_ids: Collection[int], store: str, ns: str, group: str, backup_time: int, name: str
) -> None:
    """The comment's name of one listed snapshot, on every registration of its PBS (until the next listing)."""
    backup_type, _, backup_id = group.partition("/")
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE pbs_snapshots SET guest_name = %s WHERE pbs_id = ANY(%s) AND store = %s AND ns = %s"
            " AND backup_type = %s AND backup_id = %s AND backup_time = %s",
            (name, list(pbs_ids), store, ns, backup_type, backup_id, backup_time),
        )
        conn.commit()


def list_snapshot_groups(pbs_ids: Collection[int]) -> list[dict[str, Any]]:
    """The groups (store, namespace, type, id) the last syncs listed on these PBS connections, one row each."""
    if not pbs_ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT pbs_id, store, ns, backup_type, backup_id FROM pbs_snapshots WHERE pbs_id = ANY(%s)",
            (list(pbs_ids),),
        )
        return list(cur.fetchall())


def list_snapshot_states(vmids: Collection[int], since: datetime) -> list[dict[str, Any]]:
    """Encryption and duration of the backups of guests with these VMIDs (any
    cluster) since `since` that still exist, with where they lie (`locations`).
    Bounded by the guests (index on vm_id) and the oldest snapshot of interest."""
    if not vmids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.vmid, v.guest_type, be.started_at, be.encrypted, be.duration_seconds, be.locations
            FROM vms v JOIN backup_events be ON be.vm_id = v.id
            WHERE v.vmid = ANY(%s) AND be.started_at >= %s AND be.removed_at IS NULL AND be.locations IS NOT NULL
            """,
            (list(vmids), since),
        )
        return list(cur.fetchall())


def list_backup_durations(cluster_id: int, since: datetime) -> list[dict[str, Any]]:
    """Per guest of the cluster its last 5 successful incremental runs and its
    last successful full read (from the vzdump logs): {vmid, full_backup,
    duration_seconds}, newest first."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT vmid, full_backup, duration_seconds FROM (
                SELECT v.vmid, be.full_backup, be.duration_seconds, be.started_at,
                       ROW_NUMBER() OVER (PARTITION BY be.vm_id, be.full_backup ORDER BY be.started_at DESC) AS rn
                FROM backup_events be JOIN vms v ON v.id = be.vm_id
                WHERE v.cluster_id = %s AND be.started_at >= %s AND be.status = 'ok'
                  AND be.full_backup IS NOT NULL AND be.duration_seconds IS NOT NULL
            ) recent
            WHERE (full_backup AND rn = 1) OR (NOT full_backup AND rn <= 5)
            ORDER BY vmid, started_at DESC
            """,
            (cluster_id, since),
        )
        return list(cur.fetchall())


def list_backup_failures(cluster_ids: Collection[int], since: datetime) -> list[dict[str, Any]]:
    """{cluster_id, vmid, started_at, upid} of the failed backups of these clusters since `since`."""
    if not cluster_ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.cluster_id, v.vmid, be.started_at, be.upid
            FROM backup_events be JOIN vms v ON v.id = be.vm_id
            WHERE v.cluster_id = ANY(%s) AND be.started_at >= %s AND be.status = 'failed'
            """,
            (list(cluster_ids), since),
        )
        return list(cur.fetchall())


def conductor_generation() -> tuple[Any, ...]:
    """Changes whenever a sync may have stored new history, snapshots or
    backups: the latest PVE and PBS sync times (one small query)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT (SELECT max(last_pve_sync_at) FROM clusters) AS pve,"
            " (SELECT max(last_sync_at) FROM pbs_connections) AS pbs,"
            " (SELECT count(*) FROM pbs_connections) AS connections"
        )
        row = cur.fetchone()
        return (row["pve"], row["pbs"], row["connections"])


def list_cluster_backup_runs(cluster_id: int, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """The cluster's backup runs starting before `until` and not ended before
    `since` (the node is the guest's current one: events store none)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.vmid, v.name, v.guest_type, v.node_name AS node, be.started_at, be.finished_at,
                   be.duration_seconds, be.status, be.transferred_bytes
            FROM backup_events be JOIN vms v ON v.id = be.vm_id
            WHERE v.cluster_id = %s AND be.started_at < %s AND be.started_at >= %s - INTERVAL '2 days'
            ORDER BY be.started_at
            """,
            (cluster_id, until, since),
        )
        return list(cur.fetchall())


def backup_paces(cluster_id: int, since: datetime) -> list[dict[str, Any]]:
    """(vmid, bytes per second) of the cluster's finished backups since `since`, as their vzdump logs gave it,
    oldest first: what a running backup's end is guessed from before its own log gives a pace."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT v.vmid, be.throughput_bps FROM backup_events be JOIN vms v ON v.id = be.vm_id
            WHERE v.cluster_id = %s AND be.started_at >= %s AND be.status = 'ok' AND be.throughput_bps > 0
            ORDER BY be.started_at
            """,
            (cluster_id, since),
        )
        return list(cur.fetchall())


# --- The dry run's decisions (app.services.conductor.dryrun) ----------------

_DECISION_COLUMNS = (
    "decided_at", "cluster_id", "pbs_host", "store", "ns", "grp", "node", "kind", "reason",
    "virtual_start", "virtual_end", "mode", "upid", "route_id", "aborted_at", "ended", "src_host", "src_store",
    "task_id", "snapshot_time", "src_ns",
)  # fmt: skip


def insert_conductor_decisions(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with connect() as conn, conn.cursor() as cur:
        cur.executemany(
            f"INSERT INTO conductor_decisions ({', '.join(_DECISION_COLUMNS)})"  # nosec B608
            f" VALUES ({', '.join(['%s'] * len(_DECISION_COLUMNS))})",
            [tuple((row.get(c) or "") if c == "src_ns" else row.get(c) for c in _DECISION_COLUMNS) for row in rows],
        )
        conn.commit()


def list_conductor_decisions(ending_since: datetime, mode: str | None = None) -> list[dict[str, Any]]:
    """Every decision whose virtual task ends at or after `ending_since`
    (only those of `mode`, e.g. 'dry_run', when given)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM conductor_decisions WHERE virtual_end >= %s AND (%s::text IS NULL OR mode = %s) ORDER BY id",
            (ending_since, mode, mode),
        )
        return [dict(row) for row in cur.fetchall()]


def abort_conductor_decision(decision_id: int, at: datetime) -> None:
    """A virtual task aborted at `at`: it ends there."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_decisions SET aborted_at = %s, virtual_end = LEAST(virtual_end, %s), ended = TRUE"
            " WHERE id = %s AND aborted_at IS NULL",
            (at, at, decision_id),
        )
        conn.commit()


def finish_conductor_decisions(now: datetime, older_than: datetime) -> None:
    """Mark the virtual tasks that ended by `now`; delete rows decided before `older_than`."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_decisions SET ended = TRUE WHERE NOT ended AND virtual_end <= %s AND virtual_end >= %s",
            (now, older_than),
        )
        # The latest protect/unprotect of a snapshot stays (the dry run's virtual flag, however old).
        cur.execute(
            "DELETE FROM conductor_decisions d WHERE decided_at < %s AND NOT (d.kind IN ('protect', 'unprotect')"
            " AND NOT EXISTS (SELECT 1 FROM conductor_decisions e WHERE e.kind IN ('protect', 'unprotect')"
            " AND e.mode = d.mode AND e.pbs_host = d.pbs_host AND e.store = d.store AND e.ns = d.ns AND e.grp = d.grp"
            " AND e.snapshot_time = d.snapshot_time AND e.id > d.id))",
            (older_than,),
        )
        conn.commit()


def latest_protection_decisions(mode: str) -> list[dict[str, Any]]:
    """The latest protect/unprotect decision of `mode` per snapshot, however old."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (pbs_host, store, ns, grp, snapshot_time) * FROM conductor_decisions"
            " WHERE mode = %s AND kind IN ('protect', 'unprotect') AND snapshot_time IS NOT NULL"
            " ORDER BY pbs_host, store, ns, grp, snapshot_time, id DESC",
            (mode,),
        )
        return [dict(row) for row in cur.fetchall()]


def list_backup_decisions(cluster_id: int, since: datetime) -> list[dict[str, Any]]:
    """The executor's backup decisions (mode 'active') of a cluster from `since` on, oldest first: what the night
    summary names as the reason a guest is still open."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, decided_at, grp, node, reason FROM conductor_decisions WHERE cluster_id = %s AND mode = 'active'"
            " AND kind = 'start_backup' AND decided_at >= %s ORDER BY decided_at, id",
            (cluster_id, since),
        )
        return [dict(row) for row in cur.fetchall()]


def list_running_decisions(now: datetime, mode: str = "dry_run") -> list[dict[str, Any]]:
    """The decisions of `mode` whose task runs at `now` (not aborted, no prune): one query."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT cluster_id, pbs_host, store, kind FROM conductor_decisions WHERE mode = %s AND aborted_at IS NULL"
            " AND virtual_start <= %s AND virtual_end > %s"
            " AND kind IN ('start_backup', 'start_sync', 'start_verify', 'start_gc')",
            (mode, now, now),
        )
        return [dict(row) for row in cur.fetchall()]


# --- stage 4: offsite ---

ROUTE_MODES = ("off", "dry_run", "active")
ROUTE_JOB_KINDS = ("sync_job", "emergency_sync")


def get_conductor_route(route_id: int) -> dict[str, Any] | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM conductor_route WHERE id = %s", (route_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def set_route_mode(route_id: int, mode: str) -> None:
    """A route's own switch. `dry_run_since` as for a datastore (set when it goes to dry run, kept while it
    stays, cleared when it leaves); `active_since` = now when set to active, kept otherwise."""
    if mode not in ROUTE_MODES:
        raise ValueError(f"route mode must be one of {ROUTE_MODES}: {mode!r}")
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_route SET mode = %s,"
            " dry_run_since = CASE WHEN %s = 'dry_run' THEN COALESCE(dry_run_since, now()) END,"
            " active_since = CASE WHEN %s = 'active' AND mode <> 'active' THEN now() ELSE active_since END"
            " WHERE id = %s",
            (mode, mode, mode, route_id),
        )
        conn.commit()


def conductor_routes_dry_run() -> bool:
    """Whether any route is in Dry-Run (the tick then runs, also without a cluster or datastore in Dry-Run)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM conductor_route WHERE mode = 'dry_run') AS active")
        return bool(cur.fetchone()["active"])


def conductor_routes_active() -> bool:
    """Whether any route is switched to `active` (Backup Sentinel pulls for it)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM conductor_route WHERE mode = 'active') AS active")
        return bool(cur.fetchone()["active"])


def remember_route_job(*, route_id: int, pbs_host: str, kind: str, job_id: str, original: dict[str, Any],
                       at: datetime) -> int:  # fmt: skip
    """Remember a sync job a route takeover changes (or creates) BEFORE the write; one open row per job."""
    if kind not in ROUTE_JOB_KINDS:
        raise ValueError(f"route job kind must be one of {ROUTE_JOB_KINDS}: {kind!r}")
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conductor_route_jobs (route_id, pbs_host, kind, job_id, original, taken_at)"
            " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (route_id, pbs_host, kind, job_id, Jsonb(original), at),
        )
        row_id = cur.fetchone()["id"]
        conn.commit()
    return int(row_id)


def list_route_jobs(route_id: int | None = None, *, kind: str | None = None, open_only: bool = True
                    ) -> list[dict[str, Any]]:  # fmt: skip
    where, params = [], []
    if route_id is not None:
        where.append("route_id = %s")
        params.append(route_id)
    if kind is not None:
        where.append("kind = %s")
        params.append(kind)
    if open_only:
        where.append("restored_at IS NULL")
    with connect() as conn, conn.cursor() as cur:
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        cur.execute(
            "SELECT * FROM conductor_route_jobs" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id",  # nosec B608
            params,
        )
        return [dict(row) for row in cur.fetchall()]


def update_route_job(row_id: int, original: dict[str, Any]) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE conductor_route_jobs SET original = %s WHERE id = %s", (Jsonb(original), row_id))
        conn.commit()


def mark_route_job_restored(row_id: int, at: datetime) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_route_jobs SET restored_at = %s WHERE id = %s AND restored_at IS NULL", (at, row_id)
        )
        conn.commit()


def list_sync_job_runs(pbs_ids: list[int], since: datetime, job_ids: Collection[str]) -> list[dict[str, Any]]:
    """Finished runs (kind sync) of exactly these sync jobs started at or after `since` (stage 4: the emergency
    sync jobs' runs), filtered in SQL."""
    if not pbs_ids or not job_ids:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT pbs_id, upid, kind, store, ns, grp AS "group", started_at AS started, ended_at AS ended,
                   ok, task_user AS "user", job_id
            FROM pbs_task_history
            WHERE pbs_id = ANY(%s) AND started_at >= %s AND kind = 'sync' AND job_id = ANY(%s)
                  AND ended_at IS NOT NULL
            ORDER BY started_at, upid
            """,
            (pbs_ids, since, list(job_ids)),
        )
        return list(cur.fetchall())


def upsert_pull_slot(*, job_id: str, route_id: int, pbs_host: str, store: str, slot: int, at: datetime) -> None:
    """A route's pull slot job exists (or is about to be created): one row per job id."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conductor_pull_slots (job_id, route_id, pbs_host, store, slot, created_at)"
            " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (job_id) DO UPDATE SET route_id = EXCLUDED.route_id,"
            " pbs_host = EXCLUDED.pbs_host, store = EXCLUDED.store, slot = EXCLUDED.slot",
            (job_id, route_id, pbs_host, store, slot, at),
        )
        conn.commit()


def prepare_pull_slot(job_id: str, *, ns: str, remote_ns: str, grp: str, owner: str, at: datetime) -> None:
    """The group a slot job is about to be prepared for - written BEFORE the PBS write."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE conductor_pull_slots SET ns = %s, remote_ns = %s, grp = %s, owner = %s, prepared_at = %s"
            " WHERE job_id = %s",
            (ns, remote_ns, grp, owner, at, job_id),
        )
        if cur.rowcount != 1:
            raise ValueError(f"no pull slot {job_id!r}")
        conn.commit()


def list_pull_slots(route_id: int | None = None) -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        if route_id is None:
            cur.execute("SELECT * FROM conductor_pull_slots ORDER BY route_id, slot")
        else:
            cur.execute("SELECT * FROM conductor_pull_slots WHERE route_id = %s ORDER BY slot", (route_id,))
        return [dict(row) for row in cur.fetchall()]


def delete_pull_slot(job_id: str) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM conductor_pull_slots WHERE job_id = %s", (job_id,))
        conn.commit()


# --- end stage 4 ---
