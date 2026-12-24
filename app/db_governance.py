from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.config import BACKUP_DAY_OFFSET_HOURS, DEFAULT_TIMEZONE
from app.db_clusters import gone_sql
from app.db_core import connect
from app.services.backup_location import server_name
from app.services.backup_status import (
    RESTORE_DUE_STATUSES,
    assess_backup_status,
    cadence_days,
    overall_status,
    restore_summary,
)
from app.types import RestoreTestRow

# How long a copy on another server counts (offsite syncs often run hours
# after the backup; see copy_windows for weekly syncs).
COPY_WINDOW_DAYS = 7
# Weekly sync jobs: a week between copies, plus the backup's own day and a margin.
WEEKLY_COPY_WINDOW_DAYS = 9


def copy_windows() -> dict[str, int]:
    """Copy window in days per server ("pbs:<name>" as in backup locations)
    that pull sync jobs write to: longer where they run only weekly, and following the cycle where an active
    route of Backup Sentinel pulls (`conductor.copy_window`: a copy waiting for its turn in the cycle that just
    began is not stale)."""
    from app.services.proxmox import classify_schedule

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT LOWER(p.name) AS server, j.schedule
            FROM pbs_sync_jobs j JOIN pbs_connections p ON p.id = j.pbs_id
            WHERE j.direction = 'pull' AND NOT j.own  -- Backup Sentinel's own slot/emergency jobs copy the route's
            """
        )
        windows: dict[str, int] = {}
        for row in cur.fetchall():
            days = WEEKLY_COPY_WINDOW_DAYS if classify_schedule(row["schedule"] or "") == "weekly" else COPY_WINDOW_DAYS
            key = f"pbs:{row['server']}"
            windows[key] = max(windows.get(key, COPY_WINDOW_DAYS), days)
    # Where a route of Backup Sentinel pulls: the route's cycle decides (its foreign jobs are gone, v4.25.0).
    from app.services.conductor import copy_window

    for key, days in copy_window.route_windows().items():
        windows[key] = max(windows.get(key, COPY_WINDOW_DAYS), int(days))
    return windows


def vm_governance_rows(cluster_id: int | None = None) -> list[dict[str, Any]]:
    query = """
        SELECT
            v.id,
            v.cluster_id,
            c.name AS cluster_name,
            c.slug AS cluster_slug,
            v.node_name,
            v.vmid,
            v.name AS vm_name,
            v.guest_type,
            v.ha,
            v.is_template,
            v.backup_kind,
            v.missing_since,
            {gone} AS gone,
            v.disk_bytes,
            v.memory_bytes,
            v.running AS powered_on,
            v.vcpus,
            v.hw,
            (
                SELECT COALESCE(
                    jsonb_agg(
                        jsonb_build_object(
                            'dev', d.dev, 'storage', d.storage, 'size_bytes', d.size_bytes, 'in_backup', d.in_backup
                        )
                        ORDER BY d.ordinal
                    ),
                    '[]'::jsonb
                )
                FROM vm_disks d WHERE d.vm_id = v.id
            ) AS disks,
            be_copies.copy_latest,
            be_copies.copy_storages,
            be_copies.pbs_locations,
            be_verify.last_verified_at,
            be_verify.verify_failed_at,
            COALESCE(be_verify.has_pbs, FALSE) AS has_pbs,
            CASE WHEN v.missing_since IS NOT NULL THEN (
                SELECT ARRAY(
                    SELECT DISTINCT unnest(be.storages)
                    FROM backup_events be
                    WHERE be.vm_id = v.id AND be.status = 'ok' AND be.removed_at IS NULL
                      AND COALESCE(be.size_bytes, 0) > 1
                    ORDER BY 1
                )
            ) END AS remaining_storages,
            COALESCE(p.backup_policy_override, v.backup_kind) AS effective_backup_kind,
            be_latest.started_at AS last_backup_at,
            be_latest.source AS last_backup_source,
            be_in_progress.started_at AS in_progress_since,
            COALESCE(p.owner_name, 'unassigned') AS owner_name,
            COALESCE(p.criticality, 'medium') AS criticality,
            p.backup_policy_override,
            p.restore_interval_days,
            -- A guest that is tested automatically wants its test, whatever the old "no test" class says.
            (COALESCE(p.restore_required, TRUE) OR COALESCE(p.auto_restore_enabled, FALSE)) AS restore_required,
            COALESCE(p.rpo_hours, 24) AS rpo_hours,
            COALESCE(p.notes, '') AS notes,
            COALESCE(p.auto_restore_enabled, FALSE) AS auto_restore_enabled,
            COALESCE(p.restore_cadence, 'half_year') AS restore_cadence,
            COALESCE(p.probe_require_icmp, TRUE) AS probe_require_icmp,
            COALESCE(p.hold_on_failure, FALSE) AS hold_on_failure,
            COALESCE(p.restore_retry_days, 7) AS restore_retry_days,
            p.probe_primary_ip,
            p.probe_vlan,
            p.probe_window_seconds,
            COALESCE(p.probe_tcp_ports, '{}') AS probe_tcp_ports,
            rt.tested_at AS last_restore_tested_at,
            rt.result AS last_restore_result,
            rt.recovery_type AS last_restore_recovery_type,
            rt.duration_minutes AS last_restore_duration_minutes
        FROM vms v
        JOIN clusters c ON c.id = v.cluster_id
        LEFT JOIN vm_policies p ON p.vm_id = v.id
        LEFT JOIN LATERAL (
            SELECT be.started_at, be.source
            FROM backup_events be
            WHERE be.vm_id = v.id AND be.status = 'ok' AND be.removed_at IS NULL
              AND COALESCE(be.size_bytes, 0) > 1
            ORDER BY be.started_at DESC
            LIMIT 1
        ) be_latest ON TRUE

        LEFT JOIN LATERAL (
            -- Servers holding a backup of the guest, with the latest one each;
            -- which still count as a copy is decided in Python (copy_windows).
            SELECT
                (
                    SELECT jsonb_object_agg(srv, latest)
                    FROM (
                        SELECT split_part(loc, '/', 1) AS srv, MAX(c.started_at) AS latest
                        FROM backup_events c, unnest(c.locations) AS loc
                        WHERE c.vm_id = v.id AND c.status = 'ok' AND c.removed_at IS NULL
                          AND COALESCE(c.size_bytes, 0) > 1
                        GROUP BY 1
                    ) per_server
                ) AS copy_latest,
                ARRAY(
                    SELECT DISTINCT unnest(c.storages)
                    FROM backup_events c
                    WHERE c.vm_id = v.id AND c.status = 'ok' AND c.removed_at IS NULL
                      AND COALESCE(c.size_bytes, 0) > 1 AND c.started_at >= NOW() - INTERVAL '7 days'
                    ORDER BY 1
                ) AS copy_storages,
                ARRAY(
                    SELECT DISTINCT loc
                    FROM backup_events c, unnest(c.locations) AS loc
                    WHERE c.vm_id = v.id AND c.status = 'ok' AND c.removed_at IS NULL
                      AND COALESCE(c.size_bytes, 0) > 1 AND loc LIKE 'pbs:%%'
                ) AS pbs_locations
        ) be_copies ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                MAX(c.started_at) FILTER (WHERE c.verify_state = 'ok') AS last_verified_at,
                MAX(c.started_at) FILTER (
                    WHERE c.verify_state = 'failed' AND c.started_at >= NOW() - INTERVAL '7 days'
                ) AS verify_failed_at,
                BOOL_OR(c.source = 'pbs') AS has_pbs
            FROM backup_events c
            WHERE c.vm_id = v.id AND c.status = 'ok' AND c.removed_at IS NULL AND COALESCE(c.size_bytes, 0) > 1
        ) be_verify ON TRUE
        LEFT JOIN LATERAL (
            SELECT be.started_at
            FROM backup_events be
            WHERE be.vm_id = v.id
              AND be.removed_at IS NULL
              AND be.finished_at IS NULL
              AND be.status != 'failed'
              AND COALESCE(be.size_bytes, 0) <= 1
            ORDER BY be.started_at DESC
            LIMIT 1
        ) be_in_progress ON TRUE
        LEFT JOIN LATERAL (
            SELECT tested_at, result, recovery_type, duration_minutes
            FROM restore_tests
            WHERE vm_id = v.id
            ORDER BY tested_at DESC, created_at DESC
            LIMIT 1
        ) rt ON TRUE
        WHERE (v.missing_since IS NULL OR be_latest.started_at IS NOT NULL)
    """.replace("{gone}", gone_sql("v"))
    params: list[Any] = []
    if cluster_id is not None:
        query += " AND v.cluster_id = %s"
        params.append(cluster_id)
    query += " ORDER BY c.name, v.name"

    rows: list[dict[str, Any]]
    with connect() as conn, conn.cursor() as cur:
        cur.execute(query, params)
        rows = list(cur.fetchall())

    now = datetime.now(UTC)
    windows = copy_windows()
    for row in rows:
        effective_backup_kind = row["effective_backup_kind"]
        status_backup_kind = effective_backup_kind
        if status_backup_kind == "none" and not row["backup_policy_override"]:
            status_backup_kind = "unconfigured"
        # Deleted VMs only linger for their remaining backups — no new backups
        # or restore tests are expected, so they never raise warnings.
        # One rule with the conductor (`db_clusters.gone_sql`): a guest on an offline node is never gone.
        row["vm_gone"] = bool(row["gone"])
        if row["vm_gone"]:
            status_backup_kind = "none"
        row["status_backup_kind"] = status_backup_kind
        severity, age_days = assess_backup_status(status_backup_kind, row["last_backup_at"], now)
        row["backup_severity"] = severity
        row["backup_age_days"] = age_days
        from app.i18n import t

        if status_backup_kind == "unconfigured":
            row["backup_kind_label"] = t("cluster.policy_auto")
        else:
            row["backup_kind_label"] = {
                "daily": t("cluster.policy_daily"),
                "weekly": t("cluster.policy_weekly"),
                "none": t("cluster.policy_none"),
            }.get(effective_backup_kind, effective_backup_kind)
        # Compact badge text; the full label stays in the tooltip.
        row["backup_kind_short"] = {"daily": "d", "weekly": "w", "none": "–"}.get(
            effective_backup_kind if status_backup_kind != "unconfigured" else "", row["backup_kind_label"]
        )

        row["restore_class"] = row["criticality"] if row["restore_required"] else "none"
        # Every server holding a backup of the guest is a copy (shown as ×N);
        # it is current while its latest backup is recent: 7 days, or longer
        # where weekly sync jobs feed it. A stale copy still exists but means
        # its sync has stopped.
        latest_by_server = {srv: datetime.fromisoformat(ts) for srv, ts in (row.get("copy_latest") or {}).items()}
        current = {
            srv
            for srv, latest in latest_by_server.items()
            if latest >= now - timedelta(days=windows.get(srv, COPY_WINDOW_DAYS))
        }
        if status_backup_kind == "none":
            # Backup switched off on purpose (a retired guest), or the guest is gone: no copy is fed any more,
            # and none has to be. What the servers hold stays what it is: not stale, no warning.
            current = set(latest_by_server)
        row["copy_servers"] = sorted(current)
        row["copy_count"] = len(latest_by_server)
        row["copy_current"] = len(current)
        row["copy_server_names"] = sorted(server_name(s) for s in current)
        row["copy_history"] = sorted(
            (
                {
                    "name": server_name(srv),
                    "latest": latest,
                    "current": srv in current,
                    "window": windows.get(srv, COPY_WINDOW_DAYS),
                }
                for srv, latest in latest_by_server.items()
            ),
            key=lambda c: c["name"],
        )
        row["copy_status"], row["verify_status"] = _protection_status(row, now)
        row["restore_wanted"] = restore_wanted(row)
        if row["restore_wanted"]:
            # One field governs both: the restore cadence (Turnus) is the due
            # interval — month/quarter/half_year/year → 30/91/182/365 days. The
            # old criticality-based "Restore-Intervall" is gone.
            # It governs everywhere alike: the restore queue enqueues by the cadence alone, so the status
            # here must not stretch it (a weekly backed-up guest once counted as due after a year only,
            # and stood in the queue "not overdue").
            interval_days = cadence_days(row["restore_cadence"])
            row["restore_interval_days"] = interval_days
            if row["last_restore_tested_at"] is None:
                # Never tested: due, but not "critical" — that is reserved for
                # tests that have actually expired.
                row["restore_due_status"] = "open"
                row["restore_age_days"] = None
            else:
                restore_age = (now.date() - row["last_restore_tested_at"]).days
                row["restore_age_days"] = restore_age
                # Warn ahead of the due date: 1 month for yearly intervals,
                # 2 weeks for quarterly (or shorter) ones.
                warn_lead_days = 30 if interval_days >= 180 else 14
                if restore_age >= interval_days:
                    row["restore_due_status"] = "critical"
                elif restore_age >= max(1, interval_days - warn_lead_days):
                    row["restore_due_status"] = "warning"
                else:
                    row["restore_due_status"] = "ok"
        else:
            row["restore_due_status"] = "ok"
            row["restore_age_days"] = None
        row["status_level"] = overall_status(
            row["backup_severity"], row["copy_status"], row["verify_status"], vm_gone=row["vm_gone"]
        )
        row["restore_tone"], row["restore_days"] = restore_summary(
            row["restore_due_status"],
            row["restore_age_days"],
            row["restore_interval_days"],
            required=row["restore_wanted"],
        )
    from app.db_restore import active_run_by_vm, latest_run_result_by_vm

    run_results = latest_run_result_by_vm()
    active_runs = active_run_by_vm()
    host_locations = _restore_host_locations()
    for row in rows:
        row["is_problem"] = is_problem(row)
        # Last automated/manual restore-RUN result for the VM-list result dot
        # (has failed/error too, unlike restore_tests which only logs passed/limited).
        last_run = run_results.get(row["id"]) or {}
        row["last_restore_run_result"] = last_run.get("result")
        row["last_restore_run_at"] = last_run.get("finished_at")
        row["restore_dot_result"] = restore_dot_result(row)
        # A run waiting in the queue or restoring right now (state icon).
        row["restore_run_active"] = active_runs.get(row["id"])
        # Can the restore server actually restore this VM? True/False iff one of
        # its real backup locations is among the restore host's PBS datastores;
        # None when the restore host's set is unknown (not configured / not yet
        # probed) — then we don't claim either way.
        if not host_locations:
            row["restore_matchable"] = None
        else:
            row["restore_matchable"] = bool(set(row.get("pbs_locations") or []) & host_locations)
    return rows


def _restore_host_locations() -> set[str]:
    """The restore host's cached canonical PBS locations (written by the /restore
    page / queue). Empty when unknown — then restorability is simply not shown."""
    import json

    from app.db_settings import get_settings_dict

    raw = get_settings_dict("restore_server.pbs_locations").get("restore_server.pbs_locations")
    if not raw:
        return set()
    try:
        return set(json.loads(raw))
    except ValueError, TypeError:
        return set()


def restore_wanted(row: dict[str, Any]) -> bool:
    """Whether the guest's restore test counts: it is asked for and the guest is backed up — or the guest is
    tested automatically. The restore queue goes by the automatic switch and the cadence alone, so a guest it
    tests is never "needs no test" in the status (backup policy "none", a guest that is gone aside)."""
    if not row["restore_required"]:
        return False
    return row["status_backup_kind"] != "none" or (bool(row.get("auto_restore_enabled")) and not row.get("vm_gone"))


def is_problem(row: dict[str, Any]) -> bool:
    """For the "only problems" filter. A never-tested restore ("open") alone is
    not a problem — otherwise almost every VM would match."""
    return (
        row["backup_severity"] in ("critical", "warning")
        or row["restore_due_status"] == "critical"
        or row.get("verify_status") in ("critical", "warning")
        or row.get("copy_status") == "warning"
    )


VERIFY_MAX_AGE_DAYS = 30


def restore_dot_result(row: dict[str, Any]) -> str | None:
    """Result behind the restore column's dot: the newer of the last run and the
    last valid test (passed/limited, automated or documented by hand). A
    cancelled or held run says nothing about the backup, so it is skipped — a
    test documented after a cancelled run shows green, not grey."""
    run_result, run_at = row.get("last_restore_run_result"), row.get("last_restore_run_at")
    if run_result in ("cancelled", "held"):
        run_result = run_at = None
    test_result, tested_at = row.get("last_restore_result"), row.get("last_restore_tested_at")
    if tested_at and (not run_result or not run_at or tested_at >= run_at.date()):
        return test_result
    return run_result


def _protection_status(row: dict[str, Any], now: datetime) -> tuple[str | None, str | None]:
    """(second-copy status, verify status); None where it doesn't apply.

    A single copy is "single": shown as information, not as a problem — many
    setups have exactly one PBS by design.
    """
    if row["vm_gone"]:
        return None, None
    copy_status = None
    if row["copy_count"] >= 2:
        # A second copy that stopped being refreshed protects only the past.
        copy_status = "ok" if row.get("copy_current", row["copy_count"]) >= 2 else "warning"
    elif row["copy_count"]:
        copy_status = "single"
    verify_status = None
    if row["has_pbs"]:
        failed_at, verified_at = row["verify_failed_at"], row["last_verified_at"]
        # A failure counts until a later backup verifies OK: the newer backups
        # share most chunks with the failed one, so "backed up" alone says nothing.
        if failed_at and (not verified_at or failed_at >= verified_at):
            verify_status = "critical"
        elif row.get("status_backup_kind") == "none":
            # Backup switched off on purpose (a retired guest): nothing new comes, so a verify growing old is
            # no warning either. Only a failed one still counts (above).
            verify_status = "ok" if verified_at else None
        elif not row["last_verified_at"] or now - row["last_verified_at"] > timedelta(days=VERIFY_MAX_AGE_DAYS):
            verify_status = "warning"
        else:
            verify_status = "ok"
    return copy_status, verify_status


def vm_backup_history(vm_id: int, days: int = 30) -> list[dict[str, Any]]:
    """One entry per backup day of one VM in the last `days` days, oldest first (for the detail charts).

    VMs backed up several times a day would otherwise get hundreds of bars. Like the
    table sparkline, a day is ok/deleted/failed and carries its latest successful
    backup's values; `backups` counts the runs of that day, `day` is the backup day (a night's
    backups belong to the day they started on: the day turns at noon).
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                ((started_at - make_interval(hours => %s)) AT TIME ZONE %s)::date AS day,
                MAX(started_at) AS started_at,
                COUNT(*) AS backups,
                BOOL_OR(status = 'ok' AND removed_at IS NULL) AS has_ok,
                BOOL_OR(status = 'ok') AS has_deleted,
                (ARRAY_AGG(size_bytes ORDER BY started_at DESC) FILTER (WHERE status = 'ok'))[1] AS size_bytes,
                (ARRAY_AGG(duration_seconds ORDER BY started_at DESC) FILTER (WHERE status = 'ok'))[1]
                    AS duration_seconds,
                (ARRAY_AGG(throughput_bps ORDER BY started_at DESC) FILTER (WHERE status = 'ok'))[1] AS throughput_bps,
                (ARRAY_AGG(reused_pct ORDER BY started_at DESC) FILTER (WHERE status = 'ok'))[1] AS reused_pct,
                (ARRAY_AGG(full_backup ORDER BY started_at DESC) FILTER (WHERE status = 'ok'))[1] AS full_backup
            FROM backup_events
            WHERE vm_id = %s AND started_at >= NOW() - make_interval(days => %s)
              AND (status <> 'ok' OR COALESCE(size_bytes, 0) > 1)
            GROUP BY 1
            ORDER BY 1
            """,
            (BACKUP_DAY_OFFSET_HOURS, DEFAULT_TIMEZONE, vm_id, days),
        )
        rows = list(cur.fetchall())
    for row in rows:
        has_ok, has_deleted = row.pop("has_ok"), row.pop("has_deleted")
        row["status"] = "ok" if has_ok else ("deleted" if has_deleted else "failed")
    return rows


def update_vm_restore_class(vm_id: int, restore_class: str) -> None:
    """high/medium/low → criticality (sets the interval); none → no test required."""
    required = restore_class != "none"
    criticality = restore_class if required else "medium"
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO vm_policies (vm_id, owner_name, criticality, restore_interval_days, restore_required, rpo_hours, notes)
            VALUES (%s, 'unassigned', %s, NULL, %s, 24, '')
            ON CONFLICT (vm_id) DO UPDATE SET
                criticality = EXCLUDED.criticality,
                restore_required = EXCLUDED.restore_required
            """,
            (vm_id, criticality, required),
        )
        conn.commit()


def create_restore_test(
    vm_id: int,
    tested_at: date,
    result: str,
    recovery_type: str,
    duration_minutes: int,
    evidence_note: str = "",
) -> None:
    now = datetime.now(UTC)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO restore_tests (vm_id, tested_at, result, recovery_type, duration_minutes, evidence_note, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (vm_id, tested_at, result, recovery_type, duration_minutes, evidence_note, now),
        )
        conn.commit()


def vm_disk_rows(vm_id: int) -> list[dict[str, Any]]:
    """A guest's data disks ``[{dev, storage, size_bytes}, ...]`` in display order,
    for the restore planner's per-disk bin-packing."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT dev, storage, size_bytes FROM vm_disks WHERE vm_id = %s ORDER BY ordinal",
            (vm_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def recent_restore_tests(
    cluster_id: int | None = None, *, manual_only: bool = False, limit: int = 50
) -> list[RestoreTestRow]:
    # The automated run behind a test (if any) carries start, end and checks.
    # manual_only: only the tests somebody documented by hand (no restore run behind them).
    query = """
        SELECT rt.*, v.name AS vm_name, v.vmid, c.name AS cluster_name, c.slug AS cluster_slug,
               v.disk_bytes,
               (
                   SELECT COALESCE(
                       jsonb_agg(
                           jsonb_build_object('dev', d.dev, 'storage', d.storage, 'size_bytes', d.size_bytes)
                           ORDER BY d.ordinal
                       ),
                       '[]'::jsonb
                   )
                   FROM vm_disks d WHERE d.vm_id = v.id
               ) AS disks,
               rr.started_at AS run_started_at, rr.finished_at AS run_finished_at,
               rr.duration_seconds AS run_duration_seconds, rr.checks AS run_checks
        FROM restore_tests rt
        JOIN vms v ON v.id = rt.vm_id
        JOIN clusters c ON c.id = v.cluster_id
        LEFT JOIN LATERAL (
            SELECT started_at, finished_at, duration_seconds, checks
            FROM restore_runs WHERE restore_test_id = rt.id ORDER BY id DESC LIMIT 1
        ) rr ON TRUE
    """
    params: list[Any] = []
    conditions: list[str] = []
    if cluster_id is not None:
        conditions.append("v.cluster_id = %s")
        params.append(cluster_id)
    if manual_only:
        conditions.append("NOT EXISTS (SELECT 1 FROM restore_runs x WHERE x.restore_test_id = rt.id)")
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY rt.tested_at DESC, rt.created_at DESC LIMIT %s"
    params.append(limit)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(query, params)
        return list(cur.fetchall())


def detect_backup_size_anomalies(cluster_id: int, threshold: float = 0.5) -> list[dict[str, Any]]:
    query = """
        WITH recent AS (
            SELECT
                v.id AS vm_id,
                v.name AS vm_name,
                v.vmid,
                be.size_bytes,
                be.started_at,
                ROW_NUMBER() OVER (PARTITION BY v.id ORDER BY be.started_at DESC) AS rn
            FROM backup_events be
            JOIN vms v ON v.id = be.vm_id
            WHERE v.cluster_id = %s
              AND be.status = 'ok'
              AND be.size_bytes IS NOT NULL
              AND COALESCE(be.size_bytes, 0) > 1
              AND be.removed_at IS NULL
        )
        SELECT
            vm_id, vm_name, vmid,
            MAX(CASE WHEN rn = 1 THEN size_bytes END) AS latest_size,
            AVG(CASE WHEN rn BETWEEN 2 AND 6 THEN size_bytes END) AS avg_size
        FROM recent
        WHERE rn <= 6
        GROUP BY vm_id, vm_name, vmid
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute(query, (cluster_id,))
        rows = list(cur.fetchall())
    result = []
    for row in rows:
        latest_size = row["latest_size"]
        avg_size = row["avg_size"]
        if latest_size and avg_size and avg_size > 0:
            deviation = abs(latest_size - avg_size) / avg_size
            if deviation >= threshold:
                result.append({**row, "deviation": deviation})
    return result


def encryption_audit(cluster_id: int | None = None) -> dict[str, Any]:
    # A running backup has no manifest yet, so its encryption is NULL ("not known
    # yet", not "unencrypted") — those must stay OUT of the tally, or every
    # in-flight backup reads as unencrypted and drags the percentage down.
    query = """
        SELECT
            COUNT(*) FILTER (WHERE be.status = 'ok' AND be.removed_at IS NULL AND be.encrypted IS NOT NULL) AS total_backups,
            COUNT(*) FILTER (WHERE be.status = 'ok' AND be.removed_at IS NULL AND be.encrypted = TRUE) AS encrypted_backups
        FROM backup_events be
        JOIN vms v ON v.id = be.vm_id
    """
    params: list[Any] = []
    if cluster_id is not None:
        query += " WHERE v.cluster_id = %s"
        params.append(cluster_id)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(query, params)
        row = cur.fetchone() or {"total_backups": 0, "encrypted_backups": 0}
    total = row["total_backups"] or 0
    encrypted = row["encrypted_backups"] or 0
    pct = round(encrypted / total * 100) if total else 100
    return {"total_backups": total, "encrypted_backups": encrypted, "pct_encrypted": pct}


def unencrypted_vms(cluster_id: int | None = None) -> list[dict[str, Any]]:
    query = """
        SELECT DISTINCT ON (v.id)
            v.id, v.name AS vm_name, v.vmid, v.node_name, be.started_at AS last_unencrypted_at
        FROM backup_events be
        JOIN vms v ON v.id = be.vm_id
        LEFT JOIN vm_policies p ON p.vm_id = v.id
        WHERE be.removed_at IS NULL AND be.status = 'ok' AND be.encrypted = FALSE
          AND COALESCE(be.size_bytes, 0) > 1
          AND COALESCE(p.backup_policy_override, v.backup_kind) != 'none'
    """
    params: list[Any] = []
    if cluster_id is not None:
        query += " AND v.cluster_id = %s"
        params.append(cluster_id)
    query += " ORDER BY v.id, be.started_at DESC"
    with connect() as conn, conn.cursor() as cur:
        cur.execute(query, params)
        return list(cur.fetchall())


def vm_backup_sparkline_data(cluster_id: int, days: int = 31) -> dict[int, list[dict[str, Any]]]:
    """Return per VM one entry per day for the last `days` days.

    Each entry: {"date", "status": ok|deleted|failed|none, "size_bytes", plus the
    vzdump log details of the day's latest successful backup: "duration_seconds",
    "throughput_bps", "reused_pct", "full_backup"} — all for the tooltip.

    The "backup day" boundary is shifted by BACKUP_DAY_OFFSET_HOURS (default: 12 h, noon
    to noon) so a job that finishes at 00:30 still counts for the previous evening's run.
    Timestamps are evaluated in DEFAULT_TIMEZONE so the day boundary matches
    the operator's wall clock, not UTC.
    """
    start = datetime.now(UTC) - timedelta(days=days - 1)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                be.vm_id,
                ((be.started_at - make_interval(hours => %s)) AT TIME ZONE %s)::date AS backup_date,
                BOOL_OR(be.status = 'ok' AND be.removed_at IS NULL AND COALESCE(be.size_bytes, 0) > 1) AS has_ok,
                BOOL_OR(be.status = 'ok' AND be.removed_at IS NOT NULL AND COALESCE(be.size_bytes, 0) > 1) AS has_deleted,
                BOOL_OR(be.status != 'ok') AS has_failed,
                MAX(be.size_bytes) FILTER (WHERE be.status = 'ok' AND COALESCE(be.size_bytes, 0) > 1) AS size_bytes,
                (ARRAY_AGG(be.duration_seconds ORDER BY be.started_at DESC)
                    FILTER (WHERE be.status = 'ok' AND COALESCE(be.size_bytes, 0) > 1))[1] AS duration_seconds,
                (ARRAY_AGG(be.throughput_bps ORDER BY be.started_at DESC)
                    FILTER (WHERE be.status = 'ok' AND COALESCE(be.size_bytes, 0) > 1))[1] AS throughput_bps,
                (ARRAY_AGG(be.reused_pct ORDER BY be.started_at DESC)
                    FILTER (WHERE be.status = 'ok' AND COALESCE(be.size_bytes, 0) > 1))[1] AS reused_pct,
                (ARRAY_AGG(be.full_backup ORDER BY be.started_at DESC)
                    FILTER (WHERE be.status = 'ok' AND COALESCE(be.size_bytes, 0) > 1))[1] AS full_backup
            FROM backup_events be
            JOIN vms v ON v.id = be.vm_id
            WHERE v.cluster_id = %s
              AND be.started_at >= %s
            GROUP BY be.vm_id, backup_date
            """,
            (BACKUP_DAY_OFFSET_HOURS, DEFAULT_TIMEZONE, cluster_id, start),
        )
        rows = list(cur.fetchall())
    day_status: dict[tuple[int, date], tuple[str, dict[str, Any]]] = {}
    for row in rows:
        status = (
            "ok"
            if row["has_ok"]
            else ("deleted" if row["has_deleted"] else ("failed" if row["has_failed"] else "none"))
        )
        details = {k: row[k] for k in ("size_bytes", "duration_seconds", "throughput_bps", "reused_pct", "full_backup")}
        day_status[(row["vm_id"], row["backup_date"])] = (status, details)

    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM vms WHERE cluster_id = %s", (cluster_id,))
        vm_ids = [row["id"] for row in cur.fetchall()]

    # The day-axis is the operator's wall clock — "today" is today, not a
    # shifted day. The offset only affects how individual events are bucketed
    # (long-running overnight jobs whose last VMs finish in the morning still
    # land on the day they started), not which day the rightmost dot represents.
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(DEFAULT_TIMEZONE)
    today = datetime.now(tz).date()

    result: dict[int, list[dict[str, Any]]] = {}
    for vm_id in vm_ids:
        spark = []
        for i in range(days):
            d = today - timedelta(days=days - 1 - i)
            status, details = day_status.get((vm_id, d), ("none", {}))
            spark.append({"date": d, "status": status, **details})
        result[vm_id] = spark
    return result


def restore_test_coverage(rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if rows is None:
        rows = vm_governance_rows()
    required = sum(1 for row in rows if restore_wanted(row))
    tested = sum(1 for row in rows if restore_wanted(row) and row["last_restore_tested_at"] is not None)
    overdue = sum(1 for row in rows if row["restore_due_status"] in RESTORE_DUE_STATUSES)
    # A valid test counts: "warning" is only the heads-up before it expires.
    ok = sum(1 for row in rows if restore_wanted(row) and row["restore_due_status"] in ("ok", "warning"))
    pct = (100 * ok) // required if required > 0 else 100  # whole percent, truncated: 100 only when complete
    return {"required": required, "tested": tested, "ok": ok, "overdue": overdue, "pct": pct}
