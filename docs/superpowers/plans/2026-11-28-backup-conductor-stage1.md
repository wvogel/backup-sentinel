# Backup conductor, stage 1 ("See and plan") — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Sentinel shows every scheduled job and where they really collided, lets
the operator configure target/offsite/retention per guest and datastore, and
runs the conductor's planner as a **dry run** that writes nothing to PVE/PBS.

**Architecture:** A new package `app/services/conductor/` holds a *pure* planner
(`plan(state) -> actions`) over frozen dataclasses, a settings resolver, and a
simulator that advances a fake world for tests. An observer builds the
planner's `State` from the database and the PBS/PVE read APIs; a loop in the
existing app process records the planner's decisions. Nothing in this stage
issues a write call to PVE or PBS.

**Tech Stack:** Python 3.12, FastAPI, Jinja templates, PostgreSQL (psycopg),
`unittest`-style tests run with pytest, ruff 0.14.0. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-11-28-backup-conductor-design.md`

## Global Constraints

- **No write call to PVE or PBS in this stage.** Only `api_get*`. A test
  (Task 10) fails the build if `app/services/conductor/` imports `api_send`.
- Public repository: neutral names only in code, tests, docs, changelog
  (`pve-berlin`, `pbs-a`, `vm/100`, `example.de`). No real host/site names.
- All times of day (start time, windows, end of night) are local time in
  `config.DEFAULT_TIMEZONE`; all stored timestamps are `TIMESTAMPTZ`/UTC.
- Schema changes: additive ones in `init_db()` (`CREATE TABLE IF NOT EXISTS`,
  `ADD COLUMN IF NOT EXISTS`); nothing in this plan needs `MIGRATIONS`.
- UI rules: no underlined links; box headings sit in the border
  (fieldset/legend); every user-visible string through `t()` with entries in
  both `app/i18n/de.json` and `app/i18n/en.json`; neutral default theme.
- Editing is admin-only; follow `app/web/auth.py::required_role` (POST routes
  already need a role) and CSRF as in `routes_clusters.py`.
- Defaults from the spec, verbatim: cluster start **18:30**; end of night
  **07:00**; weekly backup day **Friday**; backup slots **2**, slow **1**; GC
  interval **7 days**; verify re-check **30 days**; retention daily
  **keep-daily 30 + keep-monthly 6**, weekly **keep-weekly 5 + keep-monthly
  6**, offsite namespace **keep-last 4**; route windows **Fri 18:00 → Mon
  07:00** and **Mon–Thu 18:30 → 07:00**; cycle start **Fri 18:00**; pulls per
  direction per PBS **1**; maintenance time limit **2 h**.
- Checks before every commit: `.venv-test/bin/pytest -q`,
  `ruff check app tests scripts`, `ruff format --check app tests scripts`.
  DB tests need `BSENTINEL_DB_TESTS=1` and the ephemeral test database.
- Layout changes are checked in the local preview (`./scripts/dev.sh`) at
  1920 px before release. README, `docs/*-docs-*.md`, CHANGELOG are updated in
  the task that changes behaviour.

## Review Focus

1. **A guest with no setting at all** (new, never touched): must resolve to the
   cluster default target, daily — never to "nothing". (Task 5 test)
2. **A PBS registered under two clusters** (same physical datastore): running
   tasks and slots must be counted once, not per registration. (Task 9 test)
3. **Clock edges:** a backup that ends one second after the next day's start;
   a window that spans midnight and DST change; `now` exactly at window end.
   (Task 7 tests)
4. **Missing rights or unreachable PBS during observation:** the dry run must
   mark that datastore "unknown" and plan nothing for it, not plan as if it
   were idle. (Task 9 test)
5. **Garbage in job configs:** jobs with `vmid` lists naming deleted guests,
   `all=1` with `exclude`, pool-based jobs, disabled jobs, empty schedules.
   Prefill and inventory must not crash and must not count disabled jobs.
   (Tasks 2 and 6 tests)

---

## Release A — navigation, job inventory, real collisions

### Task 1: Labelled navigation

**Files:**
- Modify: `templates/base.html` (the `<nav class="topnav">` block)
- Modify: `static/style.css` (`.topnav`, `.header-nav-link`, mobile block ~1180)
- Modify: `app/i18n/de.json`, `app/i18n/en.json`
- Test: `tests/test_navigation.py`

**Interfaces:**
- Produces: CSS classes `header-nav-area` (labelled main item) and the existing
  `header-nav-link` (icon item); i18n keys `header.backup`, `header.restore`
  (de "Backup", "Restore", `header.reports` stays "Berichte"/"Reports").
  The Backup item gets class `conductor-<state>` later (Task 10); leave the
  hook `{% if conductor_state %} conductor-{{ conductor_state }}{% endif %}`.

- [ ] **Step 1: Failing test** — render `base.html` via the app's test client
  for `/`, `/clusters/x`, `/restore`, `/reports`:

```python
def test_three_labelled_areas(self):
    html = self.get("/")
    for label in ("Backup", "Restore", "Reports"):
        self.assertIn(f'<span class="nav-label">{label}</span>', html)
def test_active_area(self):
    self.assertRegex(self.get("/restore"), r'header-nav-area is-active[^>]*href="/restore"')
    self.assertRegex(self.get("/"), r'header-nav-area is-active[^>]*href="/"')
def test_bell_and_gear_stay_icons(self):
    html = self.get("/")
    self.assertNotIn("nav-label\">Settings", html)
```

- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** Change the nav: order Backup (`/`, active for `/` and
  `/clusters*`), Restore (`/restore`, keeps `queue-*` classes and tooltip),
  Reports (`/reports`); each `<a class="header-nav-area …"><svg …/><span
  class="nav-label">…</span></a>`. Then a separator and the icon-only links
  notifications and settings. Style: label in the header font, 13 px, weight
  600, same colours as icon links; active = accent colour plus a 2 px bottom
  bar; below 720 px width the labels hide (icons remain).
- [ ] **Step 4:** tests pass; preview at 1920 px and 375 px, header stays one
  38 px row in both.
- [ ] **Step 5:** commit `feat: labelled navigation areas`.

### Task 2: Read every scheduled job and the PBS task history

**Files:**
- Create: `app/services/job_inventory.py`
- Create: `app/db_conductor.py` (re-exported from `app/db.py` like the other `db_*` modules)
- Modify: `app/db_core.py` (`init_db`: two tables)
- Modify: `app/services/proxmox.py` (`ProxmoxInventory.backup_jobs: list[dict] = field(default_factory=list)`, filled in `fetch_cluster_inventory`)
- Modify: `app/services/pbs.py` (three fetchers), `app/web/sync.py` (record after `record_sync_jobs`)
- Test: `tests/test_job_inventory.py`, `tests/test_pbs.py` (additions), `tests/test_conductor_db.py`

**Interfaces — Produces:**

```python
# pbs.py
def fetch_pbs_job_configs(conn) -> list[dict]:
    """prune (/config/prune), verify (/config/verification), sync (/config/sync)
    jobs and one pseudo-job per datastore with a gc-schedule (/config/datastore).
    Each: {"kind": "prune"|"verify"|"sync"|"gc", "job_id", "store", "ns",
    "schedule", "enabled": bool, "comment", "raw": dict}"""
def fetch_pbs_task_history(conn, since: datetime) -> list[dict]:
    """Finished and running tasks since `since` from /nodes/localhost/tasks
    (paged, limit 500): {"upid", "kind": "backup"|"sync"|"verify"|"gc"|"prune",
    "store", "ns", "group" ("vm/100" or ""), "started": datetime,
    "ended": datetime|None, "ok": bool|None, "user"}"""
# job_inventory.py
def normalise_pve_jobs(jobs: list[dict], vms: list[dict]) -> list[dict]:
    """{"kind": "backup", "job_id", "storage", "schedule", "enabled", "comment",
    "node" (""=all), "vmids": sorted list[int] after all/exclude/pool expansion
    against existing guests, "raw"}"""
# db_conductor.py
def replace_scheduled_jobs(owner: tuple[str, int], jobs: list[dict]) -> None  # owner = ("cluster"|"pbs", id)
def list_scheduled_jobs(cluster_id: int) -> list[dict]   # PVE jobs + jobs of PBS feeding this cluster's topology
def upsert_pbs_tasks(pbs_id: int, tasks: list[dict]) -> None
def list_pbs_tasks(pbs_ids: list[int], since: datetime) -> list[dict]
def prune_pbs_tasks(older_than: datetime) -> None        # keep 35 days
```

Tables: `scheduled_jobs(owner_kind, owner_id, kind, job_id, store, ns,
storage, node, schedule, enabled, comment, vmids INTEGER[], raw JSONB, PRIMARY
KEY(owner_kind, owner_id, kind, job_id))`; `pbs_task_history(pbs_id REFERENCES
pbs_connections ON DELETE CASCADE, upid, kind, store, ns, grp, started_at,
ended_at, ok, task_user, PRIMARY KEY(pbs_id, upid))` with an index on
`(pbs_id, started_at)`.

- [ ] **Step 1: Failing tests** (fixtures as inline dicts shaped like the API):
  - `test_gc_schedule_becomes_job`: a datastore config with `gc-schedule:
    "sat 02:00"` yields `{"kind": "gc", "job_id": "gc:store-a", "enabled": True}`;
    a datastore without one yields nothing.
  - `test_disabled_prune_job`: `disable: 1` → `enabled False`.
  - `test_task_history_parses_worker_ids`: `backup` + `store-a:vm/100` →
    group `vm/100`, ns `""`; `verify_group` + `store-a:ns1/vm/100` → ns `ns1`,
    group `vm/100`; `garbage_collection` + `store-a`; `sync` (one-off) and
    `syncjob` both → kind `sync`; running task → `ended None, ok None`.
  - `test_pve_all_with_exclude`, `test_pve_vmid_list_drops_deleted_guests`,
    `test_pve_pool_job_expands`, `test_pve_disabled_job_kept_with_enabled_false`.
  - DB (gated): replace is idempotent; `list_scheduled_jobs` returns PBS jobs
    of every PBS in the cluster's topology (`topology_store`), not only the
    cluster's own registrations.
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** implement. Reuse `expand_job_vmids` and `MAINTENANCE_TYPES`.
  Missing rights on one endpoint must log to the PBS sync log
  (`synclog.job_configs_failed`) and keep old rows, like `record_sync_jobs`.
  History fetch uses `since = max(last stored started_at − 1 day, now − 8 days)`.
- [ ] **Step 4:** tests pass. **Step 5:** commit `feat: read scheduled jobs and PBS task history`.

### Task 3: Find real collisions

**Files:**
- Create: `app/services/job_collisions.py`
- Test: `tests/test_job_collisions.py`

**Interfaces — Produces:**

```python
@dataclass(frozen=True)
class Collision:
    kind: str            # "gc_verify" | "prune_during_gc" | "writers" | "node_two_passes"
    pbs_id: int | None; store: str; node: str
    start: datetime; end: datetime     # the overlap
    detail: dict                        # e.g. {"writers": 4, "limit": 2}
def find_collisions(pbs_tasks: list[dict], backup_events: list[dict],
                    slow: Callable[[int, str], bool], now: datetime) -> list[Collision]
```

Rules: `gc_verify` = a gc and a verify interval overlap on one (pbs, store);
`prune_during_gc` = a prune starts inside a gc interval; `writers` = more than
2 (slow: 1) backup tasks from *different nodes* overlap on one (pbs, store) for
at least 5 minutes — maximal intervals, one Collision per interval;
`node_two_passes` = one node has two separate vzdump runs to different storages
within one backup day. Running tasks end at `now`. The same physical store seen
through two registrations (`pbs_id`s whose connections `match_pbs_connection`
to one host) is merged before counting.

- [ ] **Step 1:** tests, one per rule plus `test_touching_intervals_do_not_collide`
  (end == start), `test_same_node_two_guests_is_not_writers`,
  `test_slow_store_limit_one`, `test_two_registrations_counted_once`.
- [ ] **Step 2–4:** fail, implement (sweep-line over interval endpoints), pass.
- [ ] **Step 5:** commit `feat: detect collisions between scheduled jobs`.

### Task 4: "Scheduled jobs" box on the cluster page — release A

**Files:**
- Create: `templates/_scheduled_jobs.html`
- Modify: `templates/cluster.html`, `app/web/routes_clusters.py` (context), `static/style.css`, i18n files
- Modify: `README.md`, `docs/user-docs-{de,en}.md`, `CHANGELOG.md`, version files
- Test: `tests/test_scheduled_jobs_view.py`

- [ ] **Step 1: Failing test:** with two jobs and one `gc_verify` collision in
  the context, the rendered box contains each job's kind label, schedule and
  "disabled" marker, and one collision line with both local times; with no
  jobs the box is absent; with jobs but no collisions it says so
  (`jobs.no_collisions`).
- [ ] **Step 3:** fieldset "Scheduled jobs" below the topology: a table (where,
  kind, what, schedule, enabled) grouped PVE / per PBS, and "Collisions in the
  last 7 days" as a list, newest first, max 20 with a "show all" toggle.
  Collision sentences are full sentences via `t()` with parameters, e.g. de
  "GC und Verify liefen gleichzeitig auf {store}: {start}–{end}".
- [ ] **Step 4:** tests pass; preview at 1920 px with seeded jobs (extend
  `scripts/dev_seed.sql` with neutral sample jobs and tasks).
- [ ] **Step 5:** release A following the project's release script
  (version bump, changelog, tag, both remotes, check CI).

---

## Release B — settings model, prefill, editing

### Task 5: Settings schema and resolver

**Files:**
- Create: `app/services/conductor/__init__.py`, `app/services/conductor/settings.py`
- Modify: `app/db_core.py` (tables/columns), `app/db_conductor.py` (CRUD)
- Test: `tests/test_conductor_settings.py`, `tests/test_conductor_db.py`

**Schema** (all additive):
- `conductor_cluster(cluster_id PK, mode TEXT DEFAULT 'off' CHECK in
  off/dry_run/active, start_time TIME DEFAULT '18:30', night_end TIME DEFAULT
  '07:00', weekly_day SMALLINT DEFAULT 4 /* Mon=0 */, default_storage TEXT,
  default_offsite_route BIGINT NULL, default_fleecing TEXT DEFAULT '')`
- `conductor_node(node_id PK REFERENCES nodes, fleecing TEXT NULL)`
- `vm_policies` + `c_backup TEXT DEFAULT 'default'` (default/none/storage),
  `c_storage TEXT`, `c_cadence TEXT DEFAULT 'daily'`, `c_offsite TEXT DEFAULT
  'default'` (default/none/route), `c_route_id BIGINT`, `c_fleecing TEXT NULL`,
  `c_retention JSONB NULL`
- `conductor_datastore(pbs_host TEXT, store TEXT, mode TEXT DEFAULT 'off',
  slow BOOLEAN DEFAULT FALSE, gc_interval_days INT DEFAULT 7,
  verify_recheck_days INT DEFAULT 30, PRIMARY KEY(pbs_host, store))` —
  `pbs_host` is the canonical host key from `backup_location` matching, so one
  physical datastore has one row however many clusters register the PBS.
- `conductor_namespace(pbs_host, store, ns, retention_daily JSONB,
  retention_weekly JSONB, PRIMARY KEY(...))`
- `conductor_route(id BIGSERIAL PK, src_host, src_store, src_ns, dst_host,
  dst_store, dst_ns, remote_name TEXT, windows JSONB, cycle_start JSONB,
  rate_in TEXT DEFAULT '', UNIQUE(src..., dst...))`
- `conductor_pbs(pbs_host PK, pulls_per_direction INT DEFAULT 1)`

**Interfaces — Produces:**

```python
Retention = dict[str, int]          # {"keep-daily": 30, "keep-monthly": 6}
DAILY_DEFAULT = {"keep-daily": 30, "keep-monthly": 6}
WEEKLY_DEFAULT = {"keep-weekly": 5, "keep-monthly": 6}
OFFSITE_DEFAULT = {"keep-last": 4}
DEFAULT_WINDOWS = [{"from": [4, "18:00"], "to": [0, "07:00"]}] + [
    {"from": [d, "18:30"], "to": [(d + 1) % 7, "07:00"]} for d in range(4)]
@dataclass(frozen=True)
class GuestPlan:
    backup: bool; storage: str | None; cadence: str     # "daily" | "weekly"
    route_id: int | None; fleecing: str                  # "" = off
    retention_override: Retention | None
    problem: str | None       # "no_default_target" | "unknown_storage" | None
def resolve_guest(vm: Mapping, policy: Mapping | None, cluster: Mapping,
                  node: Mapping | None, storages: set[str]) -> GuestPlan
def resolve_retention(guest_override: Retention | None, cadence: str | None,
                      ns_row: Mapping | None, *, pull_target: bool) -> Retention
def in_window(windows: list[dict], at: datetime, tz: ZoneInfo) -> tuple[bool, datetime | None]
    """(inside?, end of the current window in UTC or None)"""
```

- [ ] **Step 1: Failing tests:**
  - `test_untouched_guest_gets_cluster_default`: no policy row → `backup True`,
    `storage == cluster default`, `cadence "daily"` (Review Focus 1).
  - `test_template_defaults_to_no_backup`; `test_template_with_explicit_storage`.
  - `test_no_default_target_is_a_problem_not_a_skip`: cluster without default,
    guest on default → `backup True, storage None, problem "no_default_target"`.
  - `test_fleecing_precedence`: guest > node > cluster; guest `""` forces off.
  - `test_retention`: override wins whole; weekly cadence → weekly default;
    unknown guest (`cadence None`) → daily default; `pull_target=True` with no
    row → `OFFSITE_DEFAULT`.
  - `test_in_window_weekend`: Sat 12:00 inside, end Mon 07:00;
    `test_in_window_friday_1759_outside`; `test_window_end_exact_is_outside`;
    `test_window_across_dst_change` (last Sunday of March, Europe/Berlin).
- [ ] **Step 2–4:** fail, implement, pass. **Step 5:** commit `feat: conductor settings model`.

### Task 6: Prefill from today's jobs

**Files:**
- Create: `app/services/conductor/prefill.py`
- Test: `tests/test_conductor_prefill.py`

**Interfaces — Produces:**

```python
@dataclass(frozen=True)
class Proposal:
    cluster_default_storage: str | None        # storage most guests use
    guests: dict[int, dict]   # vmid -> {"storage", "cadence", "route_id"|None,
                              #          "conflict": list[str] of storages or []}
    routes: list[dict]        # conductor_route rows derived from pull jobs
    namespaces: list[dict]    # retention rows derived from enabled prune jobs
def propose(vms, pve_jobs, pbs_jobs, pbs_targets, topology) -> Proposal
```

Rules: only *enabled* jobs count. Cadence = `classify_schedule` of the guest's
job (weekly if only weekly jobs cover it). A guest in jobs to two different
storages → `conflict` lists both, `storage` = the daily one if exactly one is
daily, else None. A guest in no job → not in `guests` (it will follow the
cluster default; shown as "new"). A pull job whose source matches a cluster
target datastore/namespace → a route; guests whose group filter includes them →
that `route_id`. A prune job's keep-* → the namespace's daily retention.

- [ ] **Step 1: tests** for each rule plus `test_job_naming_deleted_guest_ignored`
  and `test_disabled_job_ignored` (Review Focus 5),
  `test_group_filter_exclude_respected`.
- [ ] **Step 2–5:** fail, implement, pass, commit `feat: propose conductor settings from existing jobs`.

### Task 7: Edit settings in place — release B

**Files:**
- Modify: `templates/cluster.html` (guest table: target/cadence/offsite column +
  multi-select bar), `templates/_topology.html` (datastore dialog), new
  `templates/_conductor_settings.html` (cluster box), `static/style.css`,
  `static/` JS where the guest table's existing inline JS lives
- Modify: `app/web/routes_clusters.py`
- Modify: docs, changelog, i18n
- Test: `tests/test_conductor_routes.py`

**Interfaces — Produces** (all POST, admin, CSRF, redirect back; audit-logged
through the existing `settings_audit_log` helper):
- `/clusters/{slug}/conductor/cluster` — start_time, night_end, weekly_day,
  default_storage, default_route, default_fleecing, mode (only `off` and
  `dry_run` accepted in this stage; `active` → 400).
- `/clusters/{slug}/conductor/guests` — `vm_ids[]` + any of backup, storage,
  cadence, offsite, route_id, fleecing, retention (keep-* fields).
- `/clusters/{slug}/conductor/apply-proposal` — writes `prefill.propose()`
  for guests without conflict and without existing conductor settings.
- `/conductor/datastore` — pbs_host, store, slow, gc_interval_days,
  verify_recheck_days, mode (`off`/`dry_run`), per-namespace retention.
- `/conductor/route/{id}` — windows, cycle_start, rate_in.

- [ ] **Step 1: Failing tests:** viewer gets 403 on each route; unknown storage
  → 400; bulk update touches exactly the posted ids; `mode=active` → 400;
  apply-proposal skips conflicted guests and reports their count.
- [ ] **Step 3:** UI: the guest table gets one compact column "Backup →
  Offsite" (e.g. `pbs-a/store1 · daily → pbs-b/offsite` or "none"), a checkbox
  per row and a bar that appears with a selection ("Set target…", "Set
  offsite…", "Set cadence…", "No backup"). Guests that only follow the default
  are shown muted; conflicts from the proposal carry a warning marker and are
  listed in the cluster box with a "decide" link. The datastore dialog opens
  from the datastore in the topology. The cluster box only appears for admins.
- [ ] **Step 4:** tests pass; preview at 1920 px: the new column must not make
  the guest table scroll horizontally with long node names (seed has them).
- [ ] **Step 5:** release B.

---

## Release C — planner, simulator, dry run

### Task 8: Planner model and backup rules

**Files:**
- Create: `app/services/conductor/model.py`, `app/services/conductor/planner.py`
- Test: `tests/test_conductor_planner_backup.py`

**Interfaces — Produces** (`model.py`, all `@dataclass(frozen=True)`):

```python
DsKey = tuple[str, str]                  # (pbs_host, store)
GroupKey = tuple[str, str, str, str]     # (pbs_host, store, ns, "vm/100")
class Task:   kind: str                  # backup|sync|verify|gc|prune|restore
              ds: DsKey; ns: str; group: str; node: str      # node: "" unless backup
              src: DsKey | None          # sync source
              started: datetime; ours: bool; cluster_id: int | None; upid: str
class Snap:   time: datetime; ended: datetime | None; verified: datetime | None; encrypted: bool
class Guest:  cluster_id: int; vmid: int; group: str; node: str; plan: GuestPlan
              target: GroupKey | None; offsite: GroupKey | None; route_id: int | None
              est_incremental_s: int; est_full_s: int; bitmap_intact: bool
              attempts: int; needs_attention: bool   # failures in the current backup day
class Datastore: key: DsKey; mode: str; slow: bool; gc_interval_days: int
              verify_recheck_days: int; last_gc_end: datetime | None; known: bool
class Cluster: id: int; mode: str; day_start: datetime   # start of the current backup day (UTC)
              week_start: datetime; pause_until: datetime | None; stopped: bool
class Node:   cluster_id: int; name: str; online: bool; maintenance_until: datetime | None
class Route:  id: int; src: tuple[str, str, str]; dst: tuple[str, str, str]
              window_open: bool; window_end: datetime | None; cycle_start: datetime
class State:  now: datetime; clusters: tuple[Cluster, ...]; nodes: tuple[Node, ...]
              guests: tuple[Guest, ...]; datastores: tuple[Datastore, ...]
              snaps: Mapping[GroupKey, tuple[Snap, ...]]; last_prune: Mapping[GroupKey, datetime]
              routes: tuple[Route, ...]; tasks: tuple[Task, ...]
              pbs_maintenance: Mapping[str, datetime]; pulls_per_direction: Mapping[str, int]
              sync_est_s: Mapping[GroupKey, int]; global_pause_until: datetime | None; global_stopped: bool
class Action: kind: str    # start_backup|start_sync|start_verify|start_gc|prune|abort
              ds: DsKey | None; ns: str; group: str; node: str; cluster_id: int | None
              route_id: int | None; upid: str; reason: str   # reason = i18n key suffix
def plan(state: State) -> list[Action]          # planner.py
def backup_slots(ds: Datastore) -> int          # 2, slow 1
def expected_backup_s(g: Guest) -> int
def is_due(g: Guest, snaps, cluster: Cluster) -> bool
```

Backup rules to implement exactly (spec "Backups", "Resources", "Priorities"):
due daily = no snapshot with `ended >= cluster.day_start`; weekly guests due if
none with `ended >= week_start`, sorted after all due dailies; order by
`expected_backup_s`, ties oldest last backup; start when node online, not in
maintenance, no backup task on it, target datastore `known`, PBS not in
maintenance, `count(backup tasks on ds) < backup_slots(ds)`; failed once →
after every other due guest of that node; `needs_attention` → never; cluster
mode `off`, paused or stopped → nothing; **never emit `abort` for a backup or a
gc** (stopped clusters: executor concern of a later stage).

- [ ] **Step 1: Failing tests** (build states with small helper factories in
  the test file):
  - `test_shortest_first_across_nodes_one_slot`: slow store, node A has a
    10 h guest, node B a 5 min guest, both idle → only B's guest starts.
  - `test_two_slots_two_nodes`; `test_third_node_waits`.
  - `test_foreign_backup_occupies_slot` (`ours=False`).
  - `test_node_busy_starts_nothing_on_that_node`.
  - `test_backup_ending_after_day_start_counts_for_new_day` and
    `…one_second_before_does_not` (Review Focus 3).
  - `test_weekly_after_dailies`; `test_weekly_not_due_midweek`.
  - `test_bitmap_lost_uses_full_estimate_and_sorts_last`.
  - `test_retry_goes_to_end_of_node_queue`; `test_needs_attention_is_left_alone`.
  - `test_unknown_datastore_plans_nothing` (Review Focus 4).
  - `test_pbs_in_maintenance_waits`; `test_node_in_maintenance_waits`.
  - `test_paused_cluster_starts_nothing`; `test_mode_off_plans_nothing`.
- [ ] **Step 2–4:** fail, implement, pass. **Step 5:** commit `feat: conductor planner — backups`.

### Task 9: Planner — prune, GC, verify, sync; shared datastores

**Files:**
- Modify: `app/services/conductor/planner.py`
- Test: `tests/test_conductor_planner_maintenance.py`, `tests/test_conductor_planner_sync.py`

Rules to implement exactly (spec sections "Prune", "Offsite sync", "Verify",
"Garbage collection", priorities table). Decisions the spec leaves implicit:
"heavy" on a datastore = any task of kind backup, sync (as source or target),
verify, gc, restore. Verify candidate order: (1) newest snapshot of guests with
a route, if unverified; (2) group with the oldest unverified or outdated
snapshot. One `start_verify` per datastore per plan. `prune` is emitted for a
group whose newest snapshot is newer than `last_prune` (or never pruned), max
20 per datastore per plan. Datastore duties need `Datastore.mode != "off"`
and no global pause/stop; sync needs the route's cluster not off/paused.

- [ ] **Step 1: Failing tests:**
  - GC: `test_gc_due_and_idle_starts`; `test_gc_not_started_while_backup_runs`;
    `test_gc_waits_for_verify`; `test_gc_never_aborted_when_backup_due`;
    `test_only_one_gc_or_verify_per_datastore`.
  - Prune: `test_prune_after_new_snapshot_whoever_wrote_it`;
    `test_prune_deferred_during_gc`; `test_prune_skipped_while_restore_of_group`.
  - Verify: `test_offsite_guests_newest_snapshot_first`;
    `test_outdated_after_recheck_days`; `test_fast_store_verify_alongside_backup`;
    `test_slow_store_verify_aborted_when_backup_due` (an `abort` action with the
    verify's upid *and* the backup's `start_backup` in the same plan);
    `test_slow_store_verify_not_started_while_sync`.
  - Sync: `test_not_outside_window`; `test_one_pull_per_direction_per_pbs`
    (two routes into one PBS → one start; opposite directions → both);
    `test_shortest_first`; `test_does_not_start_what_cannot_fit`
    (`sync_est_s` > time to `window_end`); `test_unknown_estimate_starts`;
    `test_abort_at_window_end`; `test_due_once_per_cycle`;
    `test_no_verified_encrypted_snapshot_no_sync`;
    `test_sync_starts_during_gc_even_on_slow_store`;
    `test_slow_store_sync_not_started_while_backup_runs`;
    `test_backup_starts_alongside_running_sync_on_slow_store`.
  - Shared: `test_two_clusters_one_datastore_counted_once` — tasks of both
    clusters on one `DsKey` share the 2 slots (Review Focus 2).
- [ ] **Step 2–4:** fail, implement, pass. **Step 5:** commit `feat: conductor planner — maintenance and sync`.

### Task 10: Simulator and whole-night scenarios

**Files:**
- Create: `app/services/conductor/simulator.py`
- Test: `tests/test_conductor_scenarios.py`, `tests/test_conductor_readonly.py`

**Interfaces — Produces:**

```python
class World:        # mutable; holds guests/datastores/routes/settings and a clock
    def state(self) -> State
    def apply(self, actions: list[Action]) -> None   # starts/aborts virtual tasks
    def advance(self, seconds: int) -> None          # finishes tasks whose duration elapsed,
                                                     # writes snapshots/verify marks/prune stamps
    def run(self, until: datetime, step_s: int = 60, restart_every: int | None = None) -> list[tuple[datetime, Action]]
```

`restart_every=n` rebuilds the planner input from nothing but `World` every n
steps — it proves there is no hidden state between cycles.

- [ ] **Step 1: Failing scenario tests** (each asserts invariants over the
  whole run via one helper `assert_invariants(log, world)`: never >slots
  backup tasks per datastore, never 2 backups per node, never gc+verify on one
  datastore, never prune during gc, never a sync outside its window, no gc
  abort, every backup-enabled guest has a snapshot per backup day unless a
  test says otherwise):
  - `test_ordinary_night_three_nodes`
  - `test_one_guest_takes_26_hours` (others still get their daily backup)
  - `test_node_goes_offline_midnight_and_guest_migrates`
  - `test_restart_every_cycle_gives_same_log` (compare with the unrestarted run)
  - `test_weekend_sync_runs_out_of_window_and_resumes_monday_night`
  - `test_emergency_job_tasks_appear` (foreign backups mid-run: no duplicates)
  - `test_pbs_maintenance_two_hours_then_continue`
  - `test_slow_store_one_slot_week` (7 simulated days: gc happens once,
    verify makes progress, offsite copy exists)
- [ ] **Step 2–4:** fail, implement, pass.
- [ ] **Step 5:** `test_conductor_package_never_imports_api_send` (AST scan of
  `app/services/conductor/*.py`); commit `feat: conductor simulator and scenario tests`.

### Task 11: Observer, dry-run loop and timeline — release C

**Files:**
- Create: `app/services/conductor/observer.py`, `app/services/conductor/dryrun.py`
- Create: `templates/_conductor_run.html`
- Modify: `app/web/sync.py` (third asyncio loop `conductor_loop`, every 60 s,
  on `sync_executor`), `app/main.py` (lifespan), `app/db_core.py` +
  `app/db_conductor.py` (`conductor_decisions`), `templates/cluster.html`,
  `templates/dashboard.html`, `app/web/common.py` (`conductor_state` for the
  nav marker), `static/style.css`, i18n, docs, `docs/adr/0006-…md`, changelog
- Test: `tests/test_conductor_observer.py`, `tests/test_conductor_dryrun.py`

**Interfaces — Produces:**

```python
def observe(now: datetime) -> State       # observer.py; DB + read-only API calls
def tick(now: datetime) -> None           # dryrun.py
```

- Observer sources: guests/nodes/policies from the DB; snapshots from the
  existing PBS sync data; running tasks live from
  `/nodes/localhost/tasks?running=1` per *physical* PBS (dedupe registrations
  by host key) and running vzdump tasks per cluster (the calls
  `proxmox_progress.py` already makes); estimates from `backup_events`
  (median of the last 5 incremental / last full duration per guest) and
  `pbs_task_history` (last sync per group); `bitmap_intact` from PVE task
  history: no `qmstart|qmstop|qmshutdown|qmreboot` task for the guest since its
  last successful backup, and that snapshot still exists.
  A PBS that cannot be reached or lacks rights → its datastores `known=False`.
- Dry run: `tick` observes, overlays the still-running *virtual* tasks from
  `conductor_decisions`, plans, and stores each new action as a virtual task
  with an estimated end (`expected_backup_s`, sync/verify/gc estimates;
  unknown = 1 h). Virtual tasks finishing create virtual snapshots for the
  next plan only — nothing real changes. Rows older than 14 days are deleted.
  Table `conductor_decisions(id, decided_at, cluster_id, pbs_host, store, ns,
  grp, node, kind, reason, virtual_start, virtual_end, mode)`.
- Timeline box "Run (dry run)" on the cluster page: last 24 h and next 12 h,
  one lane per node and one per datastore; real tasks (from
  `pbs_task_history`/backup events) as solid bars, the planner's virtual tasks
  as outlined bars in the same lanes; hover shows guest, times and the
  planner's reason in words. Server-rendered inline SVG (ADR 0004), time axis
  only (no y-axis). The overview shows one line per cluster: mode and what the
  dry run would be doing now.
- Nav marker: `conductor_state` = `dry_run` when any cluster/datastore is in
  dry run, else none (running/paused/stopped/emergency come in later stages).

- [ ] **Step 1: Failing tests:**
  - observer (DB-gated, API functions patched): `test_two_registrations_one_physical_pbs`
    (tasks appear once); `test_unreachable_pbs_marks_unknown`;
    `test_bitmap_lost_after_qmstop_task`; `test_estimates_from_history`.
  - dryrun (DB-gated): `test_tick_records_decision_once` (two ticks, one row);
    `test_virtual_backup_occupies_slot_next_tick`;
    `test_no_api_send_called` (patch `api_client.api_send` to raise);
    `test_mode_off_records_nothing`.
  - view: timeline renders a lane per node and datastore, virtual bars carry
    class `is-virtual`.
- [ ] **Step 2–4:** fail, implement, pass; preview at 1920 px with seeded
  history and a dry-run cluster — bars must not overlap their lane labels.
- [ ] **Step 5:** ADR 0006 "Sentinel may conduct production (opt-in)" stating
  that stage 1 is still read-only; admin and user docs (how to enable dry run,
  how to read the timeline); release C.

### Task 12: Read-only readiness check

**Files:**
- Create: `app/services/conductor/readiness.py`
- Modify: `templates/_conductor_settings.html`, `app/web/routes_clusters.py`
- Test: `tests/test_conductor_readiness.py`

**Interfaces — Produces:**

```python
@dataclass(frozen=True)
class Check: key: str; ok: bool | None; detail: str     # None = could not be determined
def check_cluster(cluster_id: int) -> list[Check]
```

Checks (all GET): PVE and PBS versions (`/version`); PVE token privileges from
`/access/permissions` against the list in the spec's *Rights*; PBS token
privileges from `/access/permissions`; every guest resolves without `problem`;
PVE storages of type pbs carrying `prune-backups` other than keep-all
(`storage_keep_limit`); for each route: the remote entry exists on the pulling
PBS, and the **owner** of the first existing offsite group
(`/admin/datastore/{store}/groups`) vs. Sentinel's token; foreign enabled jobs
(from Task 2). Shown as a checklist in the cluster's conductor box with a
"check again" button; results are not stored.

- [ ] **Step 1:** tests per check with patched fetchers, including
  `test_missing_right_named`, `test_keep_all_is_fine`,
  `test_owner_differs_reported_not_failed` (ok `None`, detail names the owner).
- [ ] **Step 2–5:** fail, implement, pass, commit; ships with release C.

## After this plan

Run the dry run on the pilot cluster for at least a week. Two open facts are
answered there, by the readiness check and by one manual, operator-approved
test pull on the pilot: the group-owner question, and whether `transfer-last=1`
with `verified-only` yields the newest *verified* snapshot. Their answers go
into the stage 2 and stage 4 plans.
