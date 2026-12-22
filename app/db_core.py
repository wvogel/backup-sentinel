from __future__ import annotations

from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import DATABASE_URL, REPORT_DIR

_pool: ConnectionPool | None = None


def _get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            DATABASE_URL,
            kwargs={"row_factory": dict_row},
            # 2 warm connections cover steady-state traffic; scale up to 15
            # under concurrent load (auto-sync + Prometheus scrape + UI).
            min_size=2,
            max_size=15,
            # Give up after 10s rather than hanging a request forever.
            timeout=10.0,
            # Recycle idle connections after 5 minutes to avoid stale TCP.
            max_idle=300.0,
            open=True,
        )
    return _pool


def connect() -> ConnectionPool.Connection:  # type: ignore[name-defined]
    return _get_pool().connection()


# --- stage 4: offsite ---
def _stage4_offsite_schema() -> list[str]:
    """The statements of migrations 35 and 36 (one source: app.db_migrations)."""
    from app.db_migrations import MIGRATIONS

    return [stmt for version, _d, stmts in MIGRATIONS if version in (35, 36) for stmt in stmts]


# --- end stage 4 ---


def init_db() -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True, mode=0o750)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS clusters (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    slug TEXT NOT NULL UNIQUE,
                    api_url TEXT NOT NULL,
                    enrollment_secret TEXT NOT NULL,
                    api_user TEXT,
                    token_id TEXT,
                    token_secret TEXT,
                    fingerprint TEXT,
                    registered_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            cur.execute("ALTER TABLE clusters DROP COLUMN IF EXISTS notes")
            cur.execute("ALTER TABLE clusters ADD COLUMN IF NOT EXISTS last_pve_sync_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE clusters ADD COLUMN IF NOT EXISTS last_pve_sync_ok BOOLEAN")
            cur.execute("ALTER TABLE clusters ADD COLUMN IF NOT EXISTS last_pve_sync_log TEXT")
            cur.execute("ALTER TABLE clusters ADD COLUMN IF NOT EXISTS last_pve_sync_success_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE clusters ADD COLUMN IF NOT EXISTS last_pve_sync_failure_started_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE clusters ADD COLUMN IF NOT EXISTS last_pve_sync_failure_notified_at TIMESTAMPTZ")
            # Corosync quorum device ({state, host, model, algorithm}); NULL = none.
            cur.execute("ALTER TABLE clusters ADD COLUMN IF NOT EXISTS qdevice JSONB")
            cur.execute(
                "ALTER TABLE clusters ADD COLUMN IF NOT EXISTS consecutive_sync_failures INTEGER NOT NULL DEFAULT 0"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS nodes (
                    id BIGSERIAL PRIMARY KEY,
                    cluster_id BIGINT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    UNIQUE(cluster_id, name)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS vms (
                    id BIGSERIAL PRIMARY KEY,
                    cluster_id BIGINT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
                    node_name TEXT NOT NULL,
                    vmid INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    backup_kind TEXT NOT NULL,
                    last_backup_at TIMESTAMPTZ,
                    UNIQUE(cluster_id, vmid)
                );
                """
            )
            # What the node is built of: {model, sockets, cores, threads, memory_bytes} (app/services/hardware.py).
            cur.execute("ALTER TABLE nodes ADD COLUMN IF NOT EXISTS hw JSONB")
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS missing_since TIMESTAMPTZ")
            # What the guest is given: whether it runs (PVE's status at the last sync), its vCPUs, and of its
            # config sockets, cores, CPU type and pinning (app/services/hardware.py). NULL: not read yet.
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS running BOOLEAN")
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS vcpus INTEGER")
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS hw JSONB")
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS guest_type TEXT NOT NULL DEFAULT 'qemu'")
            # PVE HA: {state, placement, nodes}; NULL = not HA-managed.
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS ha JSONB")
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS is_template BOOLEAN NOT NULL DEFAULT FALSE")
            # Configured RAM (maxmem) in bytes — the restore scheduler needs it to
            # decide whether a restored guest fits the host's free RAM.
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS memory_bytes BIGINT")
            # Storages the guest's PVE backup jobs write to (direct backups).
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS backup_storages TEXT[] NOT NULL DEFAULT '{}'")
            # Total provisioned disk size (sum of the guest's data disks), from
            # PVE's `maxdisk`. Drives the per-VM size shown across the UI and the
            # restore planner's fit check.
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS disk_bytes BIGINT")
            # PBS storages in the cluster's PVE config: where PVE backs up to.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pve_pbs_targets (
                    cluster_id BIGINT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
                    storage_id TEXT NOT NULL,
                    server TEXT NOT NULL,
                    fingerprint TEXT NOT NULL DEFAULT '',
                    datastore TEXT NOT NULL,
                    namespace TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (cluster_id, storage_id)
                );
                """
            )
            # Every storage in the cluster's PVE config (the conductor offers the
            # ones that can hold a fleecing image); empty `nodes` = all nodes.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pve_storages (
                    cluster_id BIGINT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
                    storage_id TEXT NOT NULL,
                    type TEXT NOT NULL DEFAULT '',
                    content TEXT[] NOT NULL DEFAULT '{}',
                    nodes TEXT[] NOT NULL DEFAULT '{}',
                    shared BOOLEAN NOT NULL DEFAULT FALSE,
                    disabled BOOLEAN NOT NULL DEFAULT FALSE,
                    PRIMARY KEY (cluster_id, storage_id)
                );
                """
            )
            # Per-disk breakdown of each guest (one row per data disk), refreshed
            # every PVE sync from `qm config` / `pct config`. Powers the per-volume
            # size bars and the restore planner's per-disk bin-packing.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS vm_disks (
                    vm_id BIGINT NOT NULL REFERENCES vms(id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL,
                    dev TEXT NOT NULL,
                    storage TEXT NOT NULL,
                    size_bytes BIGINT NOT NULL,
                    PRIMARY KEY (vm_id, dev)
                );
                """
            )
            # Whether vzdump takes the volume along (backup=0 leaves it out).
            cur.execute("ALTER TABLE vm_disks ADD COLUMN IF NOT EXISTS in_backup BOOLEAN NOT NULL DEFAULT TRUE")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS monthly_reports (
                    id BIGSERIAL PRIMARY KEY,
                    report_month DATE NOT NULL,
                    generated_at TIMESTAMPTZ NOT NULL,
                    trigger_mode TEXT NOT NULL,
                    pdf_path TEXT NOT NULL,
                    json_path TEXT NOT NULL,
                    snapshot_json JSONB NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS vm_policies (
                    vm_id BIGINT PRIMARY KEY REFERENCES vms(id) ON DELETE CASCADE,
                    owner_name TEXT NOT NULL,
                    criticality TEXT NOT NULL,
                    backup_policy_override TEXT,
                    restore_interval_days INTEGER,
                    restore_required BOOLEAN NOT NULL DEFAULT TRUE,
                    rpo_hours INTEGER NOT NULL,
                    notes TEXT NOT NULL DEFAULT ''
                );
                """
            )
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS backup_policy_override TEXT")
            cur.execute("ALTER TABLE vm_policies ALTER COLUMN restore_interval_days DROP NOT NULL")
            cur.execute("UPDATE vm_policies SET restore_interval_days = NULL WHERE restore_interval_days = 90")
            # Automated restore testing (see docs/.../automated-restore-testing-design.md §8).
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS auto_restore_enabled BOOLEAN NOT NULL DEFAULT FALSE"
            )
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS restore_cadence TEXT NOT NULL DEFAULT 'half_year'"
            )
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS probe_primary_ip TEXT")
            # probe_primary_ip is now an IP or IP/prefix (CIDR) — networks are not
            # always /24. Existing bare-IP overrides mean a /24, so make that explicit.
            cur.execute(
                "UPDATE vm_policies SET probe_primary_ip = probe_primary_ip || '/24' "
                "WHERE probe_primary_ip IS NOT NULL AND probe_primary_ip <> '' "
                "AND probe_primary_ip NOT LIKE '%/%'"
            )
            # Optional VLAN the guest tags internally (its IP is on a VLAN
            # sub-interface): trunk it through to the sandbox so it stays reachable.
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS probe_vlan INTEGER")
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS probe_tcp_ports INTEGER[] NOT NULL DEFAULT '{}'"
            )
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS probe_require_icmp BOOLEAN NOT NULL DEFAULT TRUE"
            )
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS hold_on_failure BOOLEAN NOT NULL DEFAULT FALSE"
            )
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS restore_retry_days INTEGER NOT NULL DEFAULT 7"
            )
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS next_run_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS probe_window_seconds INTEGER")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS probe_first_delay_seconds INTEGER")
            cur.execute(
                # v4.44.0-v4.45.3 had a per-guest switch for the helper's DNS/NTP answers; they are always on now
                "ALTER TABLE vm_policies DROP COLUMN IF EXISTS probe_dns_answer"
            )
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS probe_interval_seconds INTEGER")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS stall_backstop_factor REAL")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS restore_tests (
                    id BIGSERIAL PRIMARY KEY,
                    vm_id BIGINT NOT NULL REFERENCES vms(id) ON DELETE CASCADE,
                    tested_at DATE NOT NULL,
                    result TEXT NOT NULL,
                    recovery_type TEXT NOT NULL,
                    duration_minutes INTEGER NOT NULL,
                    evidence_note TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            # Automated restore testing: operational record per run (spec §14).
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS restore_runs (
                    id BIGSERIAL PRIMARY KEY,
                    vm_id BIGINT NOT NULL REFERENCES vms(id) ON DELETE CASCADE,
                    trigger TEXT NOT NULL DEFAULT 'scheduled',
                    status TEXT NOT NULL DEFAULT 'queued',
                    restore_vmid INTEGER,
                    helper_vmid INTEGER,
                    vlan_tag INTEGER,
                    mgmt_ip TEXT,
                    source_pbs TEXT,
                    source_datastore TEXT,
                    source_namespace TEXT,
                    snapshot_id TEXT,
                    target_storages TEXT[] NOT NULL DEFAULT '{}',
                    bytes_total BIGINT,
                    bytes_done BIGINT,
                    percent SMALLINT,
                    throughput_bps BIGINT,
                    eta TIMESTAMPTZ,
                    result TEXT,
                    restore_test_id BIGINT REFERENCES restore_tests(id) ON DELETE SET NULL,
                    log TEXT NOT NULL DEFAULT '',
                    checks JSONB,
                    queued_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    started_at TIMESTAMPTZ,
                    finished_at TIMESTAMPTZ,
                    duration_seconds INTEGER
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_restore_runs_status ON restore_runs(status)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_restore_runs_vm ON restore_runs(vm_id, queued_at DESC)")
            # PVE restore-task UPID: lets a restarted app re-attach to a running
            # restore instead of orphaning (and reaping) it — a deploy must not
            # interrupt an in-flight restore.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS task_upid TEXT")
            # Current pipeline step of a running run (restoring/network/helper/
            # booting/probing), for the live progress card.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS phase TEXT")
            # Wall-clock seconds spent in each pipeline phase ({phase: seconds}),
            # written once on finalize — so a finished run shows WHERE its time
            # went (the data copy, the boot, the reachability probing, …).
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS phase_timings JSONB")
            # The restored guest's IP as discovered at probe time (override,
            # recorded, or guest agent), shown read-only in the VM's settings.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS detected_ip TEXT")
            # The reachability window of the current boot (start command → give
            # up), for the live card's countdown and progress bar.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS probe_started_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS probe_ends_at TIMESTAMPTZ")
            # Per-disk copy progress while restoring ({"scsi0": 100, "scsi1": 42}),
            # so the disk bar of the running card shows which disk is being copied.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS disk_progress JSONB")
            # where each disk is restored to ({"scsi0": storage}) when a guest is spread over several storages
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS disk_targets JSONB")
            # Which stretches of each disk hold data, read from the snapshot's index before the restore
            # ({"scsi0": {"size", "data", "marks": […], "zero"}}): progress and finish time count the data.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS data_profile JSONB")
            # The restored VM's screen during its test: the latest picture per run, gone with the run.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS restore_run_screens (
                    run_id BIGINT PRIMARY KEY REFERENCES restore_runs(id) ON DELETE CASCADE,
                    png BYTEA NOT NULL,
                    taken_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    since_boot INTEGER
                )
                """
            )
            # Wall-clock start of each pipeline phase ([[phase, timestamp], …]),
            # written as the run enters it — so a run resumed after an app restart
            # still knows where its time went and can record phase_timings.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS phase_marks JSONB")
            # Operator asked to abort a running run; the worker's long loops poll
            # this and tear the environment down cleanly (status → cancelled).
            cur.execute(
                "ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN NOT NULL DEFAULT FALSE"
            )
            # Manual queue priority: the operator drag-reorders the not-yet-started
            # (queued) runs and it applies immediately. Lower sorts first; NULL
            # (never reordered) falls back to queued_at (FIFO). Both the drainer and
            # the runs table read sort_order first, then queued_at.
            cur.execute("ALTER TABLE restore_runs ADD COLUMN IF NOT EXISTS sort_order INTEGER")
            # Guest network interfaces collected from production (spec §9).
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS vm_network_interfaces (
                    vm_id BIGINT NOT NULL REFERENCES vms(id) ON DELETE CASCADE,
                    nic_index INTEGER NOT NULL,
                    mac TEXT NOT NULL,
                    ip_addresses TEXT[] NOT NULL DEFAULT '{}',
                    prefix INTEGER,
                    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
                    source TEXT NOT NULL DEFAULT '',
                    seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (vm_id, nic_index)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS backup_events (
                    id BIGSERIAL PRIMARY KEY,
                    vm_id BIGINT NOT NULL REFERENCES vms(id) ON DELETE CASCADE,
                    started_at TIMESTAMPTZ NOT NULL,
                    finished_at TIMESTAMPTZ,
                    duration_seconds INTEGER,
                    size_bytes BIGINT,
                    encrypted BOOLEAN,
                    verify_state TEXT,
                    status TEXT NOT NULL DEFAULT 'ok',
                    upid TEXT,
                    source TEXT,
                    removed_at DATE,
                    UNIQUE(vm_id, started_at)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_backup_events_started_at ON backup_events(started_at)")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_backup_events_vm_status ON backup_events(vm_id, status, removed_at)"
            )
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS storages TEXT[]")
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS fetch_origin TEXT")
            # Physical locations (see app.services.backup_location) for the second-copy check.
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS locations TEXT[]")
            # Details from finished vzdump task logs (see app.services.vzdump_log).
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS transferred_bytes BIGINT")
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS throughput_bps BIGINT")
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS reused_pct SMALLINT")
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS full_backup BOOLEAN")
            # Guest name from the backup notes (vzdump --notes-template '{{guestname}}').
            cur.execute("ALTER TABLE backup_events ADD COLUMN IF NOT EXISTS guest_name TEXT")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_backup_tasks (
                    upid TEXT PRIMARY KEY,
                    cluster_id BIGINT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
                    processed_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            # These duplicated the UNIQUE constraints' own indexes.
            cur.execute("DROP INDEX IF EXISTS idx_vms_cluster_vmid")
            cur.execute("DROP INDEX IF EXISTS idx_nodes_cluster")
            cur.execute("DROP INDEX IF EXISTS idx_clusters_slug")
            # Foreign keys get no index of their own: the latest restore test is
            # looked up per VM on every overview, and a VM delete cascades here.
            cur.execute("CREATE INDEX IF NOT EXISTS idx_restore_tests_vm ON restore_tests(vm_id, tested_at DESC)")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_processed_backup_tasks_cluster ON processed_backup_tasks(cluster_id)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pbs_connections (
                    id BIGSERIAL PRIMARY KEY,
                    cluster_id BIGINT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    api_url TEXT NOT NULL,
                    api_token_id TEXT NOT NULL,
                    api_token_secret TEXT NOT NULL,
                    fingerprint TEXT NOT NULL DEFAULT '',
                    last_sync_at TIMESTAMPTZ,
                    last_sync_ok BOOLEAN,
                    last_sync_log TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(cluster_id, api_url)
                );
                """
            )
            # Restricts a PBS connection to one namespace subtree ('' = root only),
            # e.g. a pull-sync target holding this cluster's copies.
            cur.execute("ALTER TABLE pbs_connections ADD COLUMN IF NOT EXISTS namespace TEXT NOT NULL DEFAULT ''")
            cur.execute(
                "ALTER TABLE pbs_connections ADD COLUMN IF NOT EXISTS cert_fingerprints TEXT[] NOT NULL DEFAULT '{}'"
            )
            # Other names/IPs PVE or a sync remote uses for this PBS, for when
            # it cannot be recognised automatically (e.g. unreachable network).
            cur.execute("ALTER TABLE pbs_connections ADD COLUMN IF NOT EXISTS aliases TEXT[] NOT NULL DEFAULT '{}'")
            # Registered PBS behind a PVE storage, resolved at sync time
            # (fingerprint, name, DNS or the certificate the server serves).
            cur.execute("ALTER TABLE pve_pbs_targets ADD COLUMN IF NOT EXISTS pbs_id BIGINT")
            # After pbs_connections, which it references.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pbs_sync_jobs (
                    pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                    job_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    store TEXT NOT NULL,
                    ns TEXT NOT NULL DEFAULT '',
                    remote_name TEXT NOT NULL DEFAULT '',
                    remote_host TEXT NOT NULL DEFAULT '',
                    remote_fingerprint TEXT NOT NULL DEFAULT '',
                    remote_store TEXT NOT NULL DEFAULT '',
                    remote_ns TEXT NOT NULL DEFAULT '',
                    schedule TEXT NOT NULL DEFAULT '',
                    last_run_state TEXT NOT NULL DEFAULT '',
                    last_run_at TIMESTAMPTZ,
                    next_run_at TIMESTAMPTZ,
                    PRIMARY KEY (pbs_id, job_id)
                );
                """
            )
            # Every scheduled job the backup conductor looks at (PVE backup jobs,
            # PBS prune/verify/sync jobs, GC schedules) and the PBS task history.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_jobs (
                    owner_kind TEXT NOT NULL,
                    owner_id BIGINT NOT NULL,
                    kind TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    store TEXT NOT NULL DEFAULT '',
                    ns TEXT NOT NULL DEFAULT '',
                    storage TEXT NOT NULL DEFAULT '',
                    node TEXT NOT NULL DEFAULT '',
                    schedule TEXT NOT NULL DEFAULT '',
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    comment TEXT NOT NULL DEFAULT '',
                    vmids INTEGER[] NOT NULL DEFAULT '{}',
                    raw JSONB NOT NULL DEFAULT '{}',
                    PRIMARY KEY (owner_kind, owner_id, kind, job_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pbs_task_history (
                    pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                    upid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    store TEXT NOT NULL DEFAULT '',
                    ns TEXT NOT NULL DEFAULT '',
                    grp TEXT NOT NULL DEFAULT '',
                    started_at TIMESTAMPTZ NOT NULL,
                    ended_at TIMESTAMPTZ,
                    ok BOOLEAN,
                    task_user TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (pbs_id, upid)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS pbs_task_history_started ON pbs_task_history (pbs_id, started_at)")
            # Backup conductor settings (app.services.conductor.settings).
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_cluster (
                    cluster_id BIGINT PRIMARY KEY REFERENCES clusters(id) ON DELETE CASCADE,
                    mode TEXT NOT NULL DEFAULT 'off' CHECK (mode IN ('off', 'dry_run', 'active')),
                    start_time TIME,
                    night_end TIME,
                    weekly_day SMALLINT,
                    default_storage TEXT,
                    default_offsite_route BIGINT,
                    default_fleecing TEXT NOT NULL DEFAULT ''
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_node (
                    node_id BIGINT PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
                    fleecing TEXT
                );
                """
            )
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_backup TEXT NOT NULL DEFAULT 'default'")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_storage TEXT")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_cadence TEXT NOT NULL DEFAULT 'daily'")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_offsite TEXT NOT NULL DEFAULT 'default'")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_route_id BIGINT")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_fleecing TEXT")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_retention JSONB")
            # pbs_host = lower-cased hostname: one physical datastore, one row,
            # however many clusters register the PBS.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_datastore (
                    pbs_host TEXT NOT NULL,
                    store TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'off' CHECK (mode IN ('off', 'dry_run', 'active')),
                    slow BOOLEAN NOT NULL DEFAULT FALSE,
                    gc_interval_days INTEGER,
                    verify_recheck_days INTEGER,
                    PRIMARY KEY (pbs_host, store)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_namespace (
                    pbs_host TEXT NOT NULL,
                    store TEXT NOT NULL,
                    ns TEXT NOT NULL,
                    retention_daily JSONB,
                    retention_weekly JSONB,
                    PRIMARY KEY (pbs_host, store, ns)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_route (
                    id BIGSERIAL PRIMARY KEY,
                    src_host TEXT NOT NULL,
                    src_store TEXT NOT NULL,
                    src_ns TEXT NOT NULL DEFAULT '',
                    dst_host TEXT NOT NULL,
                    dst_store TEXT NOT NULL,
                    dst_ns TEXT NOT NULL DEFAULT '',
                    remote_name TEXT NOT NULL DEFAULT '',
                    windows JSONB,
                    cycle_start JSONB,
                    rate_in TEXT NOT NULL DEFAULT '',
                    UNIQUE (src_host, src_store, src_ns, dst_host, dst_store, dst_ns)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_pbs (
                    pbs_host TEXT PRIMARY KEY,
                    pulls_per_direction INTEGER,
                    pulls_per_link INTEGER,
                    line_mbit INTEGER,
                    gc_interval_days INTEGER,
                    verify_recheck_days INTEGER,
                    retention_daily JSONB,
                    retention_weekly JSONB,
                    retention_offsite JSONB
                );
                """
            )
            # Defaults of a PBS for its datastores (empty = inherit from the app defaults).
            for column, kind in (
                ("gc_interval_days", "INTEGER"),
                ("verify_recheck_days", "INTEGER"),
                ("retention_daily", "JSONB"),
                ("retention_weekly", "JSONB"),
                ("retention_offsite", "JSONB"),
            ):
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                cur.execute(f"ALTER TABLE conductor_pbs ADD COLUMN IF NOT EXISTS {column} {kind}")
            # What the conductor's dry run decided (app.services.conductor.dryrun):
            # one row per decision; a start is a virtual task until virtual_end.
            # Rows older than 14 days are deleted by the dry run itself.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_decisions (
                    id BIGSERIAL PRIMARY KEY,
                    decided_at TIMESTAMPTZ NOT NULL,
                    cluster_id BIGINT REFERENCES clusters(id) ON DELETE CASCADE,
                    pbs_host TEXT NOT NULL DEFAULT '',
                    store TEXT NOT NULL DEFAULT '',
                    ns TEXT NOT NULL DEFAULT '',
                    grp TEXT NOT NULL DEFAULT '',
                    node TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    virtual_start TIMESTAMPTZ NOT NULL,
                    virtual_end TIMESTAMPTZ NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'dry_run',
                    upid TEXT NOT NULL DEFAULT '',
                    route_id BIGINT,
                    aborted_at TIMESTAMPTZ,
                    ended BOOLEAN NOT NULL DEFAULT FALSE,
                    src_host TEXT NOT NULL DEFAULT '',
                    src_store TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # When a switch went to dry run (set by db.set_conductor_cluster / _datastore).
            cur.execute("ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS dry_run_since TIMESTAMPTZ")
            cur.execute("ALTER TABLE conductor_datastore ADD COLUMN IF NOT EXISTS dry_run_since TIMESTAMPTZ")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_conductor_decisions_end ON conductor_decisions (virtual_end)")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_conductor_decisions_decided ON conductor_decisions (decided_at)"
            )
            # Own tasks, switches and takeover (migration 25).
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_tasks (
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
                )
                """
            )
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_tasks_upid ON conductor_tasks (upid) WHERE upid <> ''"
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_conductor_tasks_started ON conductor_tasks (started_at)")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_switches (
                    scope TEXT NOT NULL CHECK (scope IN ('global', 'pbs', 'cluster', 'node')),
                    key TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL CHECK (state IN ('pause', 'stop', 'maintenance')),
                    until TIMESTAMPTZ,
                    set_by TEXT NOT NULL DEFAULT '',
                    set_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (scope, key)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conductor_takeover (
                    id BIGSERIAL PRIMARY KEY,
                    pbs_host TEXT NOT NULL,
                    store TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('gc_schedule', 'prune_job', 'verify_job', 'emergency_prune',
                                                       'pve_retention', 'pve_backup_job', 'emergency_backup')),
                    job_id TEXT NOT NULL DEFAULT '',
                    original JSONB NOT NULL DEFAULT '{}'::jsonb,
                    taken_at TIMESTAMPTZ NOT NULL,
                    restored_at TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_conductor_takeover_store ON conductor_takeover (pbs_host, store)"
            )
            # PVE's own retention switched off by Backup Sentinel (migration 30): per cluster, one open row per object.
            cur.execute("ALTER TABLE conductor_takeover ADD COLUMN IF NOT EXISTS cluster_id BIGINT")
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_takeover_pve ON conductor_takeover (cluster_id, job_id)"
                " WHERE kind = 'pve_retention' AND restored_at IS NULL"
            )
            cur.execute("ALTER TABLE conductor_datastore ADD COLUMN IF NOT EXISTS active_since TIMESTAMPTZ")
            cur.execute("ALTER TABLE conductor_decisions ADD COLUMN IF NOT EXISTS task_id BIGINT")
            # The snapshot a protect/unprotect decision names, and the source it follows (migration 28).
            cur.execute("ALTER TABLE conductor_decisions ADD COLUMN IF NOT EXISTS snapshot_time TIMESTAMPTZ")
            cur.execute("ALTER TABLE conductor_decisions ADD COLUMN IF NOT EXISTS src_ns TEXT NOT NULL DEFAULT ''")
            for column in ("src_host", "src_store", "src_ns"):
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                cur.execute(f"ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS {column} TEXT NOT NULL DEFAULT ''")
            # Decisions per day for the reports (migration 38).
            cur.execute(
                "CREATE TABLE IF NOT EXISTS conductor_decision_days (day DATE NOT NULL, pbs_host TEXT NOT NULL"
                " DEFAULT '', store TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',"
                " n INTEGER NOT NULL, PRIMARY KEY (day, pbs_host, store, kind, reason))"
            )
            # The PBS connection that started an own task (migration 26).
            cur.execute("ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS pbs_connection_id BIGINT")
            # The log excerpt of a failed own task, the group's snapshots after a failed verify (migration 40).
            cur.execute("ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS log_excerpt TEXT")
            cur.execute("ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS group_snapshots JSONB")
            # --- stage 3: own backups, cluster takeover (migration 32; the CHECKs: in the CREATEs above) ---
            cur.execute("ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS cluster_id BIGINT")
            cur.execute("ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS node TEXT NOT NULL DEFAULT ''")
            cur.execute("ALTER TABLE conductor_tasks ADD COLUMN IF NOT EXISTS vmid INTEGER")
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_tasks_open_backup ON conductor_tasks (cluster_id, vmid)"
                " WHERE kind = 'backup' AND ended_at IS NULL"
            )
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_conductor_takeover_cluster ON conductor_takeover"
                " (cluster_id, kind, job_id) WHERE kind IN ('pve_backup_job', 'emergency_backup') AND restored_at IS NULL"
            )
            cur.execute("ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS active_since TIMESTAMPTZ")
            cur.execute("ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_attention_ack_at TIMESTAMPTZ")
            # The hourly cadence; guests missing from an incomplete inventory (migration 33).
            cur.execute("ALTER TABLE vms ADD COLUMN IF NOT EXISTS missing_unconfirmed BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_hourly_every SMALLINT"
                " CHECK (c_hourly_every BETWEEN 1 AND 12)"
            )
            cur.execute(
                "ALTER TABLE vm_policies ADD COLUMN IF NOT EXISTS c_hourly_nightly BOOLEAN NOT NULL DEFAULT TRUE"
            )
            cur.execute("ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS hourly_start TIME")
            cur.execute("ALTER TABLE conductor_cluster ADD COLUMN IF NOT EXISTS hourly_end TIME")
            # --- end stage 3 ---
            cur.execute("ALTER TABLE pbs_sync_jobs ADD COLUMN IF NOT EXISTS remote_pbs_id BIGINT")
            cur.execute("ALTER TABLE pbs_sync_jobs ADD COLUMN IF NOT EXISTS running_since TIMESTAMPTZ")
            cur.execute("ALTER TABLE pbs_sync_jobs ADD COLUMN IF NOT EXISTS running_upid TEXT")
            # Backup Sentinel's own pull slot / emergency sync jobs (migration 39).
            cur.execute("ALTER TABLE pbs_sync_jobs ADD COLUMN IF NOT EXISTS own BOOLEAN NOT NULL DEFAULT FALSE")
            # Progress is asked live and never stored (column of v2.26–v2.29).
            cur.execute("ALTER TABLE pbs_sync_jobs DROP COLUMN IF EXISTS running_percent")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS cluster_topology (
                    cluster_id BIGINT PRIMARY KEY REFERENCES clusters(id) ON DELETE CASCADE,
                    data JSONB NOT NULL,
                    built_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pbs_datastore_usage (
                    pbs_id BIGINT NOT NULL REFERENCES pbs_connections(id) ON DELETE CASCADE,
                    store TEXT NOT NULL,
                    total_bytes BIGINT NOT NULL,
                    used_bytes BIGINT NOT NULL,
                    avail_bytes BIGINT NOT NULL,
                    estimated_full_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (pbs_id, store)
                );
                """
            )
            # The month's usage as PBS keeps it (permille per step), for the chart in the diagram.
            cur.execute("ALTER TABLE pbs_datastore_usage ADD COLUMN IF NOT EXISTS history JSONB")
            cur.execute("ALTER TABLE pbs_datastore_usage ADD COLUMN IF NOT EXISTS history_start TIMESTAMPTZ")
            cur.execute("ALTER TABLE pbs_datastore_usage ADD COLUMN IF NOT EXISTS history_delta INTEGER")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS settings_audit_log (
                    id BIGSERIAL PRIMARY KEY,
                    actor TEXT NOT NULL,
                    key TEXT NOT NULL,
                    old_value TEXT NOT NULL,
                    new_value TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_log (
                    id BIGSERIAL PRIMARY KEY,
                    notification_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    cluster_name TEXT,
                    channel TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_notification_log_created_at ON notification_log(created_at)")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_dedup (
                    dedup_key TEXT PRIMARY KEY,
                    sent_at TIMESTAMPTZ NOT NULL
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_notification_dedup_sent_at ON notification_dedup(sent_at)")
            # When a claim expires ('infinity': never); filled for older rows by migration 28.
            cur.execute("ALTER TABLE notification_dedup ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ")

            # --- stage 4: offsite --- (migrations 35, 36: the route switch, route jobs, pull slots, own pulls)
            for stmt in _stage4_offsite_schema():
                cur.execute(stmt)
            # --- end stage 4 ---
            cur.execute("UPDATE clusters SET api_url = RTRIM(api_url, '/') WHERE api_url LIKE '%/'")
            cur.execute("UPDATE pbs_connections SET api_url = RTRIM(api_url, '/') WHERE api_url LIKE '%/'")
        conn.commit()

    # Apply any non-additive migrations registered in app.db_migrations
    from app.db_migrations import run_migrations

    applied = run_migrations()

    # After the migrations (they add the columns these two fill).
    import logging

    from app.db_clusters import encrypt_stored_secrets
    from app.db_migrations import AUDIT_CHAIN_MIGRATION
    from app.db_settings import seal_audit_log

    encrypted, unreadable = encrypt_stored_secrets()
    if encrypted:
        logging.getLogger(__name__).info("Stored secrets brought to the current key: %d", encrypted)
    if unreadable:
        logging.getLogger(__name__).error(
            "BSENTINEL_SECRET_KEY does not fit %d stored secrets (%s). They are left untouched. "
            "Set the key they were encrypted with, or add it as BSENTINEL_SECRET_KEY_OLD.",
            len(unreadable),
            ", ".join(unreadable),
        )
    # Entries from before the hash chain get their hash exactly once, with the
    # migration that introduced it — never later, or rows slipped into the table
    # with an empty hash would be legitimised at the next start.
    if AUDIT_CHAIN_MIGRATION in applied:
        seal_audit_log()


def bootstrap_script() -> str:
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "proxmox-bootstrap.sh"
    return script_path.read_text(encoding="utf-8")


def pbs_bootstrap_script() -> str:
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "pbs-bootstrap.sh"
    return script_path.read_text(encoding="utf-8")
