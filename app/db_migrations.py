"""Lightweight DB migrations.

The base schema is created by `init_db()` in `db_core.py` using
`CREATE TABLE IF NOT EXISTS` — sufficient for additive changes. This
module handles non-idempotent migrations (DROP COLUMN, data migrations,
schema refactors) via a numbered ledger.

Adding a migration:

    1. Append an entry to MIGRATIONS with a NEW, never-reused version number
       and one or more SQL statements (as a list of strings).
    2. Never edit existing entries.
    3. Migrations are applied in ascending version order on every startup.
    4. Each migration runs in its own transaction — if it fails, the
       schema_migrations row is NOT written, and the next restart retries.

Example:

    MIGRATIONS: list[tuple[int, str, list[str]]] = [
        (21, "drop a column", ["ALTER TABLE clusters DROP COLUMN IF EXISTS obsolete"]),
    ]
"""

from __future__ import annotations

import logging
from typing import Any

from app.db_core import connect

logger = logging.getLogger(__name__)


MIGRATIONS: list[tuple[int, str, list[str]]] = [
    # 1-11: one-off corrections of data written by earlier versions, applied and
    # removed. Numbers taken — never reuse.
    (
        12,
        "NIS2 report: when a guest was first seen; per-scope report files",
        # first_seen_at: a guest never backed up (or backed up late) counts as
        # uncovered from when it was first seen. Existing guests get their
        # earliest backup, or the migration time.
        [
            "ALTER TABLE vms ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ",
            """
            UPDATE vms SET first_seen_at = COALESCE(
                (SELECT MIN(be.started_at) FROM backup_events be WHERE be.vm_id = vms.id), now()
            )
            WHERE first_seen_at IS NULL
            """,
            "ALTER TABLE vms ALTER COLUMN first_seen_at SET DEFAULT now()",
            "ALTER TABLE vms ALTER COLUMN first_seen_at SET NOT NULL",
            "ALTER TABLE monthly_reports ADD COLUMN IF NOT EXISTS files JSONB",
        ],
    ),
    (
        13,
        "Archived reports: layout version they were rendered with",
        # Every report archived so far has the old layout (signature lines):
        # version 1. report_archive rebuilds older versions once.
        ["ALTER TABLE monthly_reports ADD COLUMN IF NOT EXISTS format INT NOT NULL DEFAULT 1"],
    ),
    (
        14,
        "NIS2 report: per-cluster start of the evidence",
        # First month the NIS2 report measures a cluster in, set by the user (e.g.
        # its VMs moved in later, with older snapshots). NULL: since it was added.
        ["ALTER TABLE clusters ADD COLUMN IF NOT EXISTS report_since DATE"],
    ),
    (
        15,
        "Evidence hardening: report hashes, append-only audit log, expiring enrollment",
        [
            # SHA-256 of every archived file ("all" / cluster slug / "json").
            "ALTER TABLE monthly_reports ADD COLUMN IF NOT EXISTS sha256 JSONB",
            # NULL = expired: secrets issued before this need renewing in the settings.
            "ALTER TABLE clusters ADD COLUMN IF NOT EXISTS enrollment_expires_at TIMESTAMPTZ",
            # Keyed hash chain over the audit log (app.db_settings); NULL only on
            # entries from before the chain, filled once at start.
            "ALTER TABLE settings_audit_log ADD COLUMN IF NOT EXISTS entry_hash TEXT",
            """
            CREATE OR REPLACE FUNCTION settings_audit_log_append_only() RETURNS trigger AS $$
            BEGIN
                IF TG_OP = 'UPDATE' AND OLD.entry_hash IS NULL AND NEW.entry_hash IS NOT NULL
                   AND ROW(NEW.id, NEW.actor, NEW.key, NEW.old_value, NEW.new_value, NEW.created_at)
                       IS NOT DISTINCT FROM
                       ROW(OLD.id, OLD.actor, OLD.key, OLD.old_value, OLD.new_value, OLD.created_at) THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'settings_audit_log is append-only';
            END
            $$ LANGUAGE plpgsql
            """,
            "DROP TRIGGER IF EXISTS settings_audit_log_no_change ON settings_audit_log",
            """
            CREATE TRIGGER settings_audit_log_no_change
            BEFORE UPDATE OR DELETE ON settings_audit_log
            FOR EACH ROW EXECUTE FUNCTION settings_audit_log_append_only()
            """,
            "DROP TRIGGER IF EXISTS settings_audit_log_no_truncate ON settings_audit_log",
            """
            CREATE TRIGGER settings_audit_log_no_truncate
            BEFORE TRUNCATE ON settings_audit_log
            FOR EACH STATEMENT EXECUTE FUNCTION settings_audit_log_append_only()
            """,
        ],
    ),
    (
        16,
        "Pinned TLS certificates of PVE/PBS hosts",
        [
            # One pin per host and port (app.services.tls_trust). `source` says where
            # the pin comes from: bootstrap / first-use / accepted. seen_*: another
            # certificate the host presented since, waiting for an admin's decision.
            """
            CREATE TABLE IF NOT EXISTS tls_pins (
                host TEXT NOT NULL,
                port INTEGER NOT NULL,
                fingerprint TEXT NOT NULL,
                source TEXT NOT NULL,
                pinned_at TIMESTAMPTZ NOT NULL,
                seen_fingerprint TEXT,
                seen_at TIMESTAMPTZ,
                PRIMARY KEY (host, port)
            )
            """,
        ],
    ),
    (
        17,
        "Snapshots per PBS datastore and what their backup tasks uploaded",
        [
            # Which snapshots exist (app.services.pbs_space): refreshed with every
            # sync, per datastore and namespace listed.
            """
            CREATE TABLE IF NOT EXISTS pbs_snapshots (
                pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                store TEXT NOT NULL,
                ns TEXT NOT NULL,
                backup_type TEXT NOT NULL,
                backup_id TEXT NOT NULL,
                backup_time BIGINT NOT NULL,
                guest_name TEXT,
                PRIMARY KEY (pbs_id, store, ns, backup_type, backup_id, backup_time)
            )
            """,
            # One row per backup task whose log was read, with the snapshot it made
            # and its upload (all NULL when the log named none): read once only.
            """
            CREATE TABLE IF NOT EXISTS pbs_backup_tasks (
                pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                upid TEXT NOT NULL,
                started_at BIGINT NOT NULL,
                store TEXT,
                ns TEXT,
                backup_type TEXT,
                backup_id TEXT,
                backup_time BIGINT,
                upload_bytes BIGINT,
                stored_bytes BIGINT,
                PRIMARY KEY (pbs_id, upid)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS pbs_backup_tasks_snapshot
                ON pbs_backup_tasks (pbs_id, store, ns, backup_type, backup_id, backup_time)
            """,
        ],
    ),
    (
        18,
        "Chunks per guest on a PBS datastore, from the snapshots' index files",
        [
            # The task logs told only what a backup newly uploaded, not what a
            # guest's backups take: replaced by counting the chunks themselves.
            "DROP TABLE IF EXISTS pbs_backup_tasks",
            # Per guest (backup group) the chunks its indexed snapshots consist
            # of: 8 bytes of each digest, one after the other. `chunks` is
            # their number, `exclusive` how many no other guest of the
            # datastore shares (NULL until counted).
            """
            CREATE TABLE IF NOT EXISTS pbs_group_chunks (
                pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                store TEXT NOT NULL,
                ns TEXT NOT NULL,
                backup_type TEXT NOT NULL,
                backup_id TEXT NOT NULL,
                digests BYTEA NOT NULL,
                chunks BIGINT NOT NULL,
                exclusive BIGINT,
                PRIMARY KEY (pbs_id, store, ns, backup_type, backup_id)
            )
            """,
            # Per indexed snapshot which of its group's chunks it uses: one bit
            # per position in pbs_group_chunks.digests.
            """
            CREATE TABLE IF NOT EXISTS pbs_snapshot_chunks (
                pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                store TEXT NOT NULL,
                ns TEXT NOT NULL,
                backup_type TEXT NOT NULL,
                backup_id TEXT NOT NULL,
                backup_time BIGINT NOT NULL,
                bitmap BYTEA NOT NULL,
                PRIMARY KEY (pbs_id, store, ns, backup_type, backup_id, backup_time)
            )
            """,
            # Per datastore what its last garbage collection counted (the mean
            # size of a chunk on disk) and whether the token may read indexes.
            """
            CREATE TABLE IF NOT EXISTS pbs_store_space (
                pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                store TEXT NOT NULL,
                disk_bytes BIGINT,
                disk_chunks BIGINT,
                denied BOOLEAN NOT NULL DEFAULT FALSE,
                PRIMARY KEY (pbs_id, store)
            )
            """,
        ],
    ),
    (
        19,
        "Chunks counted per datastore, each once",
        [
            # All guests' chunks of a datastore, a shared one counted once: the
            # total to hold against what the datastore has in use.
            "ALTER TABLE pbs_store_space ADD COLUMN IF NOT EXISTS counted_chunks BIGINT",
        ],
    ),
    (
        20,
        "Chunks per guest: no count of the chunks that are a guest's alone",
        # It was shown as "shared" next to what a guest takes; the list no
        # longer has that column, so nothing reads it.
        ["ALTER TABLE pbs_group_chunks DROP COLUMN IF EXISTS exclusive"],
    ),
    (
        21,
        "One cadence for monitoring and the conductor: carry the old backup frequency over",
        # The backup frequency of a guest (vm_policies.backup_policy_override: what monitoring expects)
        # and the conductor's cadence / "no backup" are one setting now, written together. What was
        # chosen only in the old place is copied to the conductor fields that are still at their
        # defaults ("daily" needs nothing: that is the conductor's default). Running it again changes nothing.
        [
            "UPDATE vm_policies SET c_cadence = 'weekly' WHERE backup_policy_override = 'weekly' AND c_cadence = 'daily'",
            "UPDATE vm_policies SET c_backup = 'none' WHERE backup_policy_override = 'none' AND c_backup = 'default'",
            # And the other way: "no backup" or a weekly cadence set at the conductor settings (v3.34/v3.35) is
            # what monitoring expects, too. A daily cadence cannot be told from the default: it stays "as detected".
            "UPDATE vm_policies SET backup_policy_override = 'none' WHERE backup_policy_override IS NULL AND c_backup = 'none'",
            "UPDATE vm_policies SET backup_policy_override = 'weekly' WHERE backup_policy_override IS NULL AND c_cadence = 'weekly'",
        ],
    ),
    (
        22,
        "Snapshots: unfinished ones, and verification and encryption per copy",
        # The conductor needs to know where a snapshot was verified (a pull copies
        # the source's verification: the verify task's UPID names its node), and
        # sees a backup in progress by its unfinished snapshot. Additive only.
        [
            "ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS finished BOOLEAN NOT NULL DEFAULT TRUE",
            "ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS verify_state TEXT",
            "ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS verify_upid TEXT",
            "ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS encrypted BOOLEAN",
        ],
    ),
    (
        23,
        "Snapshots: whether the listing that stored them carried the verification",
        # Rows from before migration 22 have verify_state NULL whether verified
        # or not; until a datastore is listed again the conductor plans no verify there.
        ["ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS verify_listed BOOLEAN NOT NULL DEFAULT FALSE"],
    ),
    (
        24,
        "Conductor: run settings are inherited (NULL = inherit) instead of stored defaults",
        # The cluster's times, the datastore's GC interval and verify re-check age and the PBS's pull limit
        # become "inherit from the level above" when empty (PBS -> app defaults -> built-in constant, see
        # app.services.conductor.settings). A row that stores exactly what the built-in constant is
        # becomes empty, so it follows the defaults from now on; every other number stays. The literals
        # below are the constants of that day (18:30, 07:00, Friday, 7 days, 30 days, 1 pull): a
        # migration must not follow later changes of the code. At the time of this migration no app
        # default exists, so no effective value changes. Running it again changes nothing.
        [
            "ALTER TABLE conductor_cluster ALTER COLUMN start_time DROP NOT NULL",
            "ALTER TABLE conductor_cluster ALTER COLUMN start_time DROP DEFAULT",
            "ALTER TABLE conductor_cluster ALTER COLUMN night_end DROP NOT NULL",
            "ALTER TABLE conductor_cluster ALTER COLUMN night_end DROP DEFAULT",
            "ALTER TABLE conductor_cluster ALTER COLUMN weekly_day DROP NOT NULL",
            "ALTER TABLE conductor_cluster ALTER COLUMN weekly_day DROP DEFAULT",
            "UPDATE conductor_cluster SET start_time = NULL WHERE start_time = '18:30'",
            "UPDATE conductor_cluster SET night_end = NULL WHERE night_end = '07:00'",
            "UPDATE conductor_cluster SET weekly_day = NULL WHERE weekly_day = 4",
            "ALTER TABLE conductor_datastore ALTER COLUMN gc_interval_days DROP NOT NULL",
            "ALTER TABLE conductor_datastore ALTER COLUMN gc_interval_days DROP DEFAULT",
            "ALTER TABLE conductor_datastore ALTER COLUMN verify_recheck_days DROP NOT NULL",
            "ALTER TABLE conductor_datastore ALTER COLUMN verify_recheck_days DROP DEFAULT",
            "UPDATE conductor_datastore SET gc_interval_days = NULL WHERE gc_interval_days = 7",
            "UPDATE conductor_datastore SET verify_recheck_days = NULL WHERE verify_recheck_days = 30",
            "ALTER TABLE conductor_pbs ALTER COLUMN pulls_per_direction DROP NOT NULL",
            "ALTER TABLE conductor_pbs ALTER COLUMN pulls_per_direction DROP DEFAULT",
            "UPDATE conductor_pbs SET pulls_per_direction = NULL WHERE pulls_per_direction = 1",
        ],
    ),
    (
        25,
        "Conductor: own tasks, switches and takeover (stage 2)",
        # What Sentinel started on a PBS (so a restart never starts it twice), the pause/stop/maintenance
        # switches and what a takeover disabled (so a hand-back restores exactly that). Additive only.
        [
            """CREATE TABLE IF NOT EXISTS conductor_tasks (
    id BIGSERIAL PRIMARY KEY,
    pbs_host TEXT NOT NULL,
    store TEXT NOT NULL,
    ns TEXT NOT NULL DEFAULT '',
    grp TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    upid TEXT NOT NULL DEFAULT '',
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    ok BOOLEAN,
    detail TEXT NOT NULL DEFAULT '',
    snapshot_time TIMESTAMPTZ,
    keep JSONB
)""",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_tasks_upid ON conductor_tasks (upid) WHERE upid <> ''",
            "CREATE INDEX IF NOT EXISTS idx_conductor_tasks_started ON conductor_tasks (started_at)",
            """CREATE TABLE IF NOT EXISTS conductor_switches (
    scope TEXT NOT NULL CHECK (scope IN ('global', 'pbs')),
    key TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('pause', 'stop', 'maintenance')),
    until TIMESTAMPTZ,
    set_by TEXT NOT NULL DEFAULT '',
    set_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, key)
)""",
            """CREATE TABLE IF NOT EXISTS conductor_takeover (
    id BIGSERIAL PRIMARY KEY,
    pbs_host TEXT NOT NULL,
    store TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('gc_schedule', 'prune_job', 'verify_job', 'emergency_prune')),
    job_id TEXT NOT NULL DEFAULT '',
    original JSONB NOT NULL DEFAULT '{}'::jsonb,
    taken_at TIMESTAMPTZ NOT NULL,
    restored_at TIMESTAMPTZ
)""",
            "CREATE INDEX IF NOT EXISTS idx_conductor_takeover_store ON conductor_takeover (pbs_host, store)",
            "ALTER TABLE conductor_datastore ADD COLUMN IF NOT EXISTS active_since TIMESTAMPTZ",
            "ALTER TABLE conductor_decisions ADD COLUMN IF NOT EXISTS task_id BIGINT",
        ],
    ),
    (
        26,
        "Conductor: the PBS connection that started an own task",
        # Status and abort of a task go through the connection that started it (PBS lets only the starting
        # auth-id abort without Sys.Modify). Additive only.
        ["ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS pbs_connection_id BIGINT"],
    ),
    (
        27,
        "Conductor: a namespace that is not pruned",
        # An explicit "do not prune" per namespace (a prune job without any keep-* is adopted as this at
        # takeover): it resolves to no retention, never to a default. Additive only.
        ["ALTER TABLE conductor_namespace ADD COLUMN IF NOT EXISTS no_prune BOOLEAN NOT NULL DEFAULT FALSE"],
    ),
    (
        28,
        "Snapshots: the protected flag; protections and their source; when an alert's dedup expires",
        # Protection follows the source (the conductor protects the offsite copy of a protected snapshot):
        # the listing's `protected` per snapshot, NULL = not listed yet (unknown, nothing is decided on it);
        # which snapshot a protect/unprotect names and the source namespace it follows (provenance, stored
        # with the own task and the decision). A notification's dedup key gets its own expiry ('infinity' =
        # never); keys stored before keep the 24 h every key had then (v3.41.2), counted from their sending - a
        # longer backfill would mute alerts already sent for weeks after the upgrade. Additive; running it again
        # changes nothing.
        [
            "ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS protected BOOLEAN",
            "ALTER TABLE conductor_decisions ADD COLUMN IF NOT EXISTS snapshot_time TIMESTAMPTZ",
            "ALTER TABLE conductor_decisions ADD COLUMN IF NOT EXISTS src_ns TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS src_host TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS src_store TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS src_ns TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE notification_dedup ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ",
            "UPDATE notification_dedup SET expires_at = sent_at + interval '1 day' WHERE expires_at IS NULL",
        ],
    ),
    (
        29,
        "PVE storages: their own retention",
        # PVE prunes a guest's group on the PBS after each backup by the storage's retention (task 9c shows it):
        # `prune-backups` as configured, or the legacy `maxfiles=N`; '' = none. Additive only.
        ["ALTER TABLE pve_storages ADD COLUMN IF NOT EXISTS prune_backups TEXT NOT NULL DEFAULT ''"],
    ),
    (
        30,
        "Conductor: PVE's own retention switched off by Sentinel",
        # The button "In PVE abstellen" (task 9d) remembers the original `prune-backups` of a PVE storage or
        # backup job before it writes: a takeover row of kind `pve_retention`, per CLUSTER (cluster_id, job_id =
        # "storage:<id>" / "job:<id>"; pbs_host/store stay ''), at most one open row per object. Additive;
        # running it again changes nothing.
        [
            "ALTER TABLE conductor_takeover ADD COLUMN IF NOT EXISTS cluster_id BIGINT",
            "ALTER TABLE conductor_takeover DROP CONSTRAINT IF EXISTS conductor_takeover_kind_check",
            "ALTER TABLE conductor_takeover ADD CONSTRAINT conductor_takeover_kind_check CHECK (kind IN"
            " ('gc_schedule', 'prune_job', 'verify_job', 'emergency_prune', 'pve_retention'))",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_takeover_pve ON conductor_takeover (cluster_id, job_id)"
            " WHERE kind = 'pve_retention' AND restored_at IS NULL",
        ],
    ),
    (
        31,
        "Conductor: own tasks by datastore and start",
        # The timeline and the trimming of own tasks (older than 90 days, protections kept) read conductor_tasks
        # per datastore and start time. Additive; running it again changes nothing.
        [
            "CREATE INDEX IF NOT EXISTS idx_conductor_tasks_store_started"
            " ON conductor_tasks (pbs_host, store, started_at)",
        ],
    ),
    # --- stage 3 (backups): 32-34 ---
    (
        32,
        "Conductor: own backups, cluster and node switches, cluster takeover",
        # A backup Sentinel starts on PVE is an own task of kind `backup` with its guest (cluster_id, node, vmid);
        # at most ONE open per guest (the database's guard against two backups of one guest). A cluster can be
        # paused/stopped and a node put into maintenance (switch scopes `cluster`, `node`). A cluster's takeover
        # remembers the PVE backup jobs it disabled and the emergency backup jobs it created (one open row per
        # cluster, kind and job). The CHECKs are re-created with every kind so far: a later migration that
        # re-creates one must keep 'cluster', 'node', 'pve_backup_job' and 'emergency_backup'. Additive; running it
        # again changes nothing.
        [
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS cluster_id BIGINT",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS node TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS vmid INTEGER",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_tasks_open_backup ON conductor_tasks (cluster_id, vmid)"
            " WHERE kind = 'backup' AND ended_at IS NULL",
            "ALTER TABLE conductor_switches DROP CONSTRAINT IF EXISTS conductor_switches_scope_check",
            "ALTER TABLE conductor_switches ADD CONSTRAINT conductor_switches_scope_check CHECK (scope IN"
            " ('global', 'pbs', 'cluster', 'node'))",
            "ALTER TABLE conductor_takeover DROP CONSTRAINT IF EXISTS conductor_takeover_kind_check",
            "ALTER TABLE conductor_takeover ADD CONSTRAINT conductor_takeover_kind_check CHECK (kind IN"
            " ('gc_schedule', 'prune_job', 'verify_job', 'emergency_prune', 'pve_retention', 'pve_backup_job',"
            " 'emergency_backup'))",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_takeover_cluster ON conductor_takeover"
            " (cluster_id, kind, job_id) WHERE kind IN ('pve_backup_job', 'emergency_backup') AND restored_at IS NULL",
            "ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS active_since TIMESTAMPTZ",
            "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_attention_ack_at TIMESTAMPTZ",
        ],
    ),
    (
        33,
        "Conductor: hourly cadence; guests missing from an incomplete inventory",
        # A guest of cadence `hourly` is backed up every N hours (1..12) within its cluster's daytime window and,
        # unless switched off, also at night (its daily backup). The window is the cluster's (NULL = the built-in
        # 07:00-19:00). A guest that went missing in a sync where suspiciously many did (`missing_unconfirmed`) is
        # not "gone" until the next sync confirms it. Additive; running it again changes nothing.
        [
            "ALTER TABLE vms ADD COLUMN IF NOT EXISTS missing_unconfirmed BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_hourly_every SMALLINT"
            " CHECK (c_hourly_every BETWEEN 1 AND 12)",
            "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_hourly_nightly BOOLEAN NOT NULL DEFAULT TRUE",
            "ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS hourly_start TIME",
            "ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS hourly_end TIME",
        ],
    ),
    # --- stage 4: offsite ---
    (
        35,
        "Conductor offsite: route switch, route jobs, pull slots",
        # A route's own switch (off / dry run / active), the sync jobs a route takeover changed (remembered before
        # the write, restored at hand-back) and the route's pull slot jobs (the group each was last prepared for:
        # written BEFORE the PBS write, so a crash between run and record still names the group). Additive;
        # running it again changes nothing.
        [
            "ALTER TABLE conductor_route ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'off'",
            "ALTER TABLE conductor_route DROP CONSTRAINT IF EXISTS conductor_route_mode_check",
            "ALTER TABLE conductor_route ADD CONSTRAINT conductor_route_mode_check"
            " CHECK (mode IN ('off', 'dry_run', 'active'))",
            "ALTER TABLE conductor_route ADD COLUMN IF NOT EXISTS dry_run_since TIMESTAMPTZ",
            "ALTER TABLE conductor_route ADD COLUMN IF NOT EXISTS active_since TIMESTAMPTZ",
            """CREATE TABLE IF NOT EXISTS conductor_route_jobs (
    id BIGSERIAL PRIMARY KEY,
    route_id BIGINT NOT NULL,
    pbs_host TEXT NOT NULL,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('sync_job', 'emergency_sync')),
    original JSONB NOT NULL DEFAULT '{}'::jsonb,
    taken_at TIMESTAMPTZ NOT NULL,
    restored_at TIMESTAMPTZ
)""",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_route_jobs_open ON conductor_route_jobs (pbs_host, job_id)"
            " WHERE restored_at IS NULL",
            """CREATE TABLE IF NOT EXISTS conductor_pull_slots (
    job_id TEXT PRIMARY KEY,
    route_id BIGINT NOT NULL,
    pbs_host TEXT NOT NULL,
    store TEXT NOT NULL,
    slot INT NOT NULL,
    ns TEXT NOT NULL DEFAULT '',
    remote_ns TEXT NOT NULL DEFAULT '',
    grp TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    prepared_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL
)""",
        ],
    ),
    (
        36,
        "Conductor offsite: own pulls and job ids in the task history",
        # An own pull names its route and slot job; a stored PBS task names the sync job a `syncjob` ran.
        # Additive; running it again changes nothing.
        [
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS route_id BIGINT",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS job_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE pbs_task_history ADD COLUMN IF NOT EXISTS job_id TEXT NOT NULL DEFAULT ''",
        ],
    ),
    # --- end stage 4 ---
    # --- stage 5 (restore tests, reports): 38 (34, 37 unused) ---
    (
        38,
        "Conductor: decisions per day for the reports",
        # conductor_decisions are trimmed after 14 days; the monthly report needs how often the executor and the
        # restore gate held something back over the whole month. One row per local day, datastore, kind and
        # reason (mode 'active' only), rebuilt for the last days by conductor_report.rollup. Additive;
        # running it again changes nothing.
        [
            "CREATE TABLE IF NOT EXISTS conductor_decision_days (day DATE NOT NULL, pbs_host TEXT NOT NULL DEFAULT '',"
            " store TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL,"
            " PRIMARY KEY (day, pbs_host, store, kind, reason))",
        ],
    ),
    (
        39,
        "Sync jobs: Sentinel's own marked in the stored job list",
        # The stored PBS sync jobs include Sentinel's own pull slot and emergency sync jobs (stage 4); the
        # diagram draws one line per route (conductor/route_lines.py) and needs to tell them apart: id prefix AND
        # comment mark, read with the job list. Additive; running it again changes nothing.
        [
            "ALTER TABLE pbs_sync_jobs ADD COLUMN IF NOT EXISTS own BOOLEAN NOT NULL DEFAULT FALSE",
        ],
    ),
    (
        40,
        "Conductor: the log excerpt of a failed own task, the group's snapshots after a failed verify",
        # An own task that ended failed keeps the lines of its PBS/PVE task log that say why (the Run tab, the
        # notification); a failed own verify keeps the backup times of its group as PBS listed them right after
        # it (a verify of that group is not started again until the group changed). On the own task's row: they
        # live exactly as long as it does (trim_own_tasks). Nullable, no backfill. Additive; running it again
        # changes nothing.
        [
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS log_excerpt TEXT",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS group_snapshots JSONB",
        ],
    ),
    (
        41,
        "Conductor: maintenance windows per cluster",
        # A planned pause of one cluster with a reason, one-time (start_at, UTC) or weekly (weekday Monday = 0,
        # local start_time in the app's time zone); 15 minutes to 7 days. "End now" ends only the current
        # occurrence (ended_occurrence_start / ended_at / ended_by). A window goes with its cluster. Additive;
        # running it again changes nothing.
        [
            """CREATE TABLE IF NOT EXISTS conductor_maintenance (
                id BIGSERIAL PRIMARY KEY,
                cluster_id BIGINT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK (kind IN ('once', 'weekly')),
                start_at TIMESTAMPTZ,
                weekday SMALLINT CHECK (weekday BETWEEN 0 AND 6),
                start_time TIME,
                duration_minutes INTEGER NOT NULL CHECK (duration_minutes BETWEEN 15 AND 10080),
                reason TEXT NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 200),
                created_by TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_by TEXT,
                updated_at TIMESTAMPTZ,
                ended_occurrence_start TIMESTAMPTZ,
                ended_at TIMESTAMPTZ,
                ended_by TEXT,
                CHECK ((kind = 'once' AND start_at IS NOT NULL AND weekday IS NULL AND start_time IS NULL)
                    OR (kind = 'weekly' AND start_at IS NULL AND weekday IS NOT NULL AND start_time IS NOT NULL))
            )""",
            "CREATE INDEX IF NOT EXISTS idx_conductor_maintenance_cluster ON conductor_maintenance (cluster_id)",
        ],
    ),
    (
        42,
        "Conductor: a running maintenance window can be extended",
        # "Extend" adds minutes to the occurrence that holds only (extended_occurrence_start names it); a weekly
        # series keeps its duration next week. Additive; running it again changes nothing.
        [
            "ALTER TABLE conductor_maintenance ADD COLUMN IF NOT EXISTS extended_occurrence_start TIMESTAMPTZ",
            "ALTER TABLE conductor_maintenance ADD COLUMN IF NOT EXISTS extended_minutes INTEGER",
            "ALTER TABLE conductor_maintenance ADD COLUMN IF NOT EXISTS extended_by TEXT",
        ],
    ),
    (
        43,
        "Conductor: a night and a daytime window are judged for missed backups once",
        # The backup day (its start) whose night was judged for `backup_missed`, the day whose hourly window was
        # judged for `hourly_missed`: a guest a settings change makes due later is no miss. Additive.
        [
            "ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS night_judged_for TIMESTAMPTZ",
            "ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS hourly_judged_for DATE",
        ],
    ),
    (
        44,
        "Conductor: how often a group is verified (days), per datastore and PBS",
        # NULL = inherit (PBS, app default, built-in 5). Additive.
        [
            "ALTER TABLE conductor_datastore ADD COLUMN IF NOT EXISTS verify_every_days INTEGER",
            "ALTER TABLE conductor_pbs ADD COLUMN IF NOT EXISTS verify_every_days INTEGER",
        ],
    ),
    (
        45,
        "Conductor: pulls at once per link (one source PBS into this PBS)",
        # NULL = inherit (app default, built-in 8 = no limit beside the one per PBS). Additive.
        ["ALTER TABLE conductor_pbs ADD COLUMN IF NOT EXISTS pulls_per_link INTEGER"],
    ),
    (
        46,
        "Conductor: a cluster's hand-back can be closed for good",
        # Set by the button "Kein Zurück": from then on the cluster cannot be handed back to its PVE jobs in the
        # interface and the takeover checklist is no longer shown. NULL = open. Additive.
        [
            "ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS no_return_at TIMESTAMPTZ",
            "ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS no_return_by TEXT",
        ],
    ),
    (
        47,
        "Conductor: estimates by size (snapshot sizes, a PBS's line, what an estimate assumed)",
        # A snapshot's size as PBS lists it (NULL: not listed since); a PBS's line in Mbit/s (NULL = inherit,
        # built-in 600); what the estimate of an own verify or pull assumed (bytes to read or move, and for a
        # pull its share of the line in bit/s), so the next estimate learns from how long it really took.
        # Additive.
        [
            "ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS size_bytes BIGINT",
            "ALTER TABLE conductor_pbs ADD COLUMN IF NOT EXISTS line_mbit INTEGER",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS est_bytes BIGINT",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS est_bps BIGINT",
        ],
    ),
    (
        48,
        "Conductor: a snapshot's disks with their sizes",
        # {archive file name: bytes} as PBS lists them (NULL: not listed since): a running pull's log names the
        # disks it is through with, so what is left of it is known by size. Additive.
        ["ALTER TABLE pbs_snapshots ADD COLUMN IF NOT EXISTS archive_sizes JSONB"],
    ),
    (
        49,
        "PVE storages: the preallocation of new images",
        # storage.cfg's `preallocation` as the storage list gives it ('' = not set: PVE's default `metadata`;
        # '?' = not read since this column exists). A fleecing image of a large disk created with metadata
        # preallocation on a NAS outlasts PVE's storage lock and the backup aborts. Additive.
        ["ALTER TABLE pve_storages ADD COLUMN IF NOT EXISTS preallocation TEXT NOT NULL DEFAULT '?'"],
    ),
    (
        50,
        "PVE storages: what the id stands for on the node",
        # The thin pool / volume group / ZFS or Ceph pool behind a storage id ("pve/data" behind local-lvm), as
        # the storage list gives it ('' = none, or not read since this column exists). Shown beside the id in
        # the fleecing selects: PVE's disk views name the pool, not the id. Additive.
        ["ALTER TABLE pve_storages ADD COLUMN IF NOT EXISTS backing TEXT NOT NULL DEFAULT ''"],
    ),
    (
        51,
        "Conductor: what an ended pull fetched, volume by volume",
        # [{snapshot, archive, bytes, rate, done}] from the ended pull's log (NULL: not read yet). PBS keeps the
        # chunks of a pull aborted at its window's end; the next run - often of a newer snapshot - only fetches
        # what changed. Its display tells a volume the target has an older state of from one it has nothing of.
        # Additive.
        ["ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS pull_fetched JSONB"],
    ),
    (
        52,
        "Conductor: read threads of a verify, per datastore",
        # NULL = one on a slow datastore, else the PBS's own setting. Sent only to a PBS from 4.1 on. Additive.
        ["ALTER TABLE conductor_datastore ADD COLUMN IF NOT EXISTS verify_read_threads INTEGER"],
    ),
    (
        53,
        "Conductor: a guest's own retention of its offsite copy",
        # NULL = the offsite retention of the route's target. Additive.
        ["ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_retention_offsite JSONB"],
    ),
    (
        54,
        "Conductor: a backup of one guest on request",
        # One row per request ("Jetzt sichern"): what was asked (now or in the night, a comment, how many days
        # the snapshot stays protected), what became of it (`outcome` NULL = open) and the snapshot it made with
        # the protection Backup Sentinel set and removes again. An own backup started for a request carries its
        # id (`conductor_tasks.request_id`: provenance) and whether the guest was due anyway at its start. Additive.
        [
            """
            CREATE TABLE IF NOT EXISTS conductor_backup_requests (
                id BIGSERIAL PRIMARY KEY,
                cluster_id BIGINT NOT NULL,
                vmid INTEGER NOT NULL,
                requested_at TIMESTAMPTZ NOT NULL,
                requested_by TEXT NOT NULL DEFAULT '',
                run TEXT NOT NULL CHECK (run IN ('now', 'night')),
                comment TEXT NOT NULL DEFAULT '',
                protect_days INTEGER NOT NULL DEFAULT 0,
                not_before TIMESTAMPTZ NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                task_id BIGINT,
                ended_at TIMESTAMPTZ,
                outcome TEXT CHECK (outcome IN ('ok', 'failed', 'expired', 'withdrawn')),
                detail TEXT NOT NULL DEFAULT '',
                pbs_host TEXT NOT NULL DEFAULT '',
                store TEXT NOT NULL DEFAULT '',
                ns TEXT NOT NULL DEFAULT '',
                grp TEXT NOT NULL DEFAULT '',
                snapshot_time TIMESTAMPTZ,
                protect_until TIMESTAMPTZ,
                protected_at TIMESTAMPTZ,
                release_asked_at TIMESTAMPTZ,
                notes_at TIMESTAMPTZ,
                released_at TIMESTAMPTZ,
                release TEXT CHECK (release IN ('expired', 'manual', 'foreign', 'gone', 'never'))
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_backup_requests_open"
            " ON conductor_backup_requests (cluster_id, vmid) WHERE outcome IS NULL",
            "CREATE INDEX IF NOT EXISTS idx_conductor_backup_requests_guest"
            " ON conductor_backup_requests (cluster_id, vmid, requested_at)",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS request_id BIGINT",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS request_due BOOLEAN NOT NULL DEFAULT FALSE",
        ],
    ),
    (
        55,
        "Conductor: a garbage collection on request",
        # When an admin asked for a GC of the datastore ahead of its interval ("GC jetzt"); NULL = not asked.
        # The request is open for 24 hours and until a GC ended successfully after it. Additive.
        ["ALTER TABLE conductor_datastore ADD COLUMN IF NOT EXISTS gc_requested_at TIMESTAMPTZ"],
    ),
    (
        56,
        "Conductor: what a garbage collection freed",
        # Of an ended own GC, as PBS counted it: the bytes it removed and the bytes it could not remove yet
        # (chunks unused but touched within PBS's 24-hour grace). NULL = not read (yet). Additive.
        [
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS gc_removed_bytes BIGINT",
            "ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS gc_pending_bytes BIGINT",
        ],
    ),
    (
        57,
        "Conductor: how many snapshots an own verify checks",
        # Counted once, at the start, by the rule the task was started with (PBS's filter, a named snapshot, or
        # the whole group): PBS itself counts every snapshot of the group and skips the verified ones. What a
        # running verify shows is counted against it. NULL = not known (started before this). Additive.
        ["ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS est_snapshots INTEGER"],
    ),
    (
        58,
        "Conductor: the data a verify read per archive",
        # {archive: bytes} of the first snapshot an own verify read (`pbs.verify_data`): that one is read whole,
        # so it is the data the archive holds, not its size. The next verify of the group shows it beside each
        # volume's size and counts its end from it. {} = read, nothing found; NULL = not read yet. Additive.
        ["ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS verify_data JSONB"],
    ),
    (
        59,
        "Conductor: what an own backup transferred",
        # Bytes an ended own backup transferred, as its vzdump log counted it, read when the backup is settled:
        # the timeline shows it at once, not only after the next PVE sync. NULL = not read, or its log names
        # none. Additive.
        ["ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS backup_bytes BIGINT"],
    ),
    (
        60,
        "Conductor: what an ended verify read, volume by volume",
        # `pbs.verify_result` of an ended own verify (its first snapshot's volumes with data, time, pace and
        # errors, the snapshots after it together) plus the archives' sizes: the timeline's tooltip keeps
        # showing them after the end. NULL = not read; {} = read, its log shows no snapshot. Additive.
        ["ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS verify_result JSONB"],
    ),
    (
        61,
        "Conductor: a verify reads with two threads at least",
        # v4.67.0 made two the minimum and lifted a stored 1 to the empty setting. Since v4.67.1 the field
        # takes 1 again and empty means four; this stays as it ran.
        ["UPDATE conductor_datastore SET verify_read_threads = NULL WHERE verify_read_threads < 2"],
    ),
]


AUDIT_CHAIN_MIGRATION = 15  # the migration that added settings_audit_log.entry_hash


def _ensure_migrations_table(cur: Any) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INT PRIMARY KEY,
            description TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def _applied_versions(cur: Any) -> set[int]:
    cur.execute("SELECT version FROM schema_migrations")
    return {row["version"] for row in cur.fetchall()}


def run_migrations() -> list[int]:
    """Apply all pending migrations in ascending version order.

    Called at startup from `init_db()`. Idempotent — already-applied
    migrations are skipped via the `schema_migrations` ledger. Returns the
    versions applied by this call.
    """
    with connect() as conn, conn.cursor() as cur:
        _ensure_migrations_table(cur)
        conn.commit()
        applied = _applied_versions(cur)

    pending = sorted((v, d, s) for v, d, s in MIGRATIONS if v not in applied)
    if not pending:
        return []

    for version, description, statements in pending:
        logger.info("Applying migration %d: %s", version, description)
        with connect() as conn, conn.cursor() as cur:
            try:
                for stmt in statements:
                    cur.execute(stmt)
                cur.execute(
                    "INSERT INTO schema_migrations (version, description) VALUES (%s, %s)",
                    (version, description),
                )
                conn.commit()
                logger.info("Migration %d applied", version)
            except Exception as exc:
                conn.rollback()
                logger.error("Migration %d failed: %s", version, exc)
                raise
    return [version for version, _description, _statements in pending]
