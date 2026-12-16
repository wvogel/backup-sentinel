# Backup now Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An admin queues one backup of a guest ("Jetzt sichern"), optionally commented and protected for a chosen number of days; Backup Sentinel runs it through planner and executor before all other due backups and removes the protection afterwards.

**Architecture:** A request row (`conductor_backup_requests`) is observed into the `State`; the pure planner makes its guest the first backup candidate (reason `requested`) and plans protect / unprotect of the snapshot it made; `backup_exec` starts and settles it, `executor` writes the flag and the notes. The web layer only creates, withdraws and releases rows.

**Tech Stack:** Python 3.14, FastAPI, Jinja2, psycopg 3 / PostgreSQL 16, pytest, ruff 0.14.

**Spec:** `docs/superpowers/specs/2026-12-16-backup-now-design.md`

## Global Constraints

- No new shape of a PVE write; the PBS writes are `pbs_write.set_protected` and `pbs_write.set_notes`.
- The planner stays pure (no DB, no clock, no I/O).
- Provenance is stored: `conductor_tasks.request_id`, `request_due`; never derived from times.
- `PROTECT_DAYS_DEFAULT = 7`, `PROTECT_DAYS_MAX = 365`, comment at most 200 characters, one line.
- A `now` request expires 24 h after it was made, a `night` request at the end of its night window.
- A cluster or (when protection or a comment is asked) target datastore not `active`: no request.
- UI: "Backup Sentinel" in full, guests as "NAME vm/102", "Dry-Run", no underlined links, box headings in the border.
- Public repository: no site data in tests, docs, changelog.
- `ruff check app tests scripts` and `ruff format --check app tests scripts` clean; suite green with `BSENTINEL_DB_TESTS=1`, sharded and serially.

## Review Focus

- Request pressed while the cluster is stopped / paused / in maintenance: it waits, shows why, starts nothing.
- A `now` request outside the night window on a guest that is not due: starts; a normal guest beside it does not.
- A protect whose live flag is already `true`: never recorded as ours, never removed later.
- A requested backup that fails outside the night: the guest's night attempts and "needs attention" unchanged.
- The snapshot of a done request before its protect: not pruned in between.

---

### Task 1: Database

**Files:** Modify `app/db_migrations.py` (migration 54), `app/db_conductor_backup.py`; create `app/db_backup_requests.py` (exported through `app/db.py`); test `tests/test_backup_requests_db.py`.

**Produces:**
- `class BackupRequestOpen(Exception)`
- `create_backup_request(*, cluster_id, vmid, run, comment, protect_days, requested_by, requested_at, not_before, expires_at) -> int`
- `get_backup_request(request_id) -> dict | None`, `open_backup_requests(cluster_id=None) -> list[dict]`
- `list_backup_requests(cluster_id, vmid=None, *, since) -> list[dict]` (open, younger than `since`, or still protected)
- `end_backup_request(request_id, *, outcome, at, detail="") -> bool` (only while open)
- `set_backup_request_task(request_id, task_id)`, `set_backup_request_snapshot(request_id, *, pbs_host, store, ns, grp, snapshot_time, protect_until)`
- `request_protections() -> list[dict]` (outcome ok, snapshot known, `protect_until` set, not released)
- `mark_request_protected(request_id, at)`, `ask_request_release(request_id, at) -> bool`, `release_backup_request(request_id, *, at, release)`
- `request_notes() -> list[dict]`, `mark_request_notes(request_id, at)`
- `record_own_backup(..., request_id: int | None = None, request_due: bool = False)`

- [ ] Tests: create / second open one raises / end only once / protections and notes lists / fresh schema has the columns.
- [ ] Implement, run, commit.

### Task 2: Model, observer, planner

**Files:** Modify `app/services/conductor/model.py`, `observer.py`, `planner.py`; test `tests/test_conductor_planner_requests.py`, extend `tests/test_conductor_own_counts.py`.

**Produces:**
- `model.BackupRequest(id, cluster_id, vmid, run, requested_at, not_before, expires_at)`; `model.RequestProtection(request_id, until, own, release_now)`
- `State.backup_requests: tuple[BackupRequest, ...]`, `State.request_protect: Mapping[tuple[GroupKey, datetime], RequestProtection]`
- `planner.requested(state) -> dict[tuple[int, int], BackupRequest]` (startable by time), `planner.request_holds(state) -> dict[int, str]` (request id -> reason, "" = starts)
- Actions: `start_backup` reason `requested`; `protect` reason `requested`; `unprotect` reason `request_over`.

- [ ] Tests: priority before hourly / daily / weekly and oldest first; `now` ignores the night, `night` does not; stop, pause, maintenance, busy node, full slots hold it and `request_holds` names each; needs-attention and back-off do not; expired and not-yet are no candidates; protect / unprotect / unknown flag / human's flag; prune hold; `protected_without_copy` leaves requested snapshots out; a failed requested backup counts as an attempt only with `request_due`.
- [ ] Implement, run, commit.

### Task 3: Executor

**Files:** Modify `app/services/conductor/backup_exec.py`, `executor.py`, `engine.py`, `dryrun.py`; test `tests/test_conductor_backup_requests_exec.py`.

- Start: fresh re-read (`request_gone`), `request_id` / `request_due` on the own task, night check skipped for `run == "now"`.
- Settle: ok -> snapshot from the log (`vzdump_log.PBS_ARCHIVE_RE`), `protect_until`; failure -> `failed` + notification `backup_request_failed`; busy / not started / aborted -> stays open; lost -> `failed`. `expire_requests(now)` -> `expired` + notification.
- Protection: live flag on the action's own datastore; results on the request (`protected_at`, `release` = `expired | manual | foreign | gone | never`).
- Notes: `<existing> - <comment>` once (`notes_at`).

- [ ] Tests for each branch above with the fakes of `tests/fake_pve.py` / `fake_pbs.py`.
- [ ] Implement, run, commit.

### Task 4: Web

**Files:** Modify `app/web/routes_conductor_backup.py`, `app/services/conductor/validate.py`, `page.py`, `timeline_view.py`, `templates/_vm_backup_settings.html`, `templates/cluster.html` (list symbol), static CSS / JS, `app/i18n/de.json`, `en.json`, notification kinds; create `app/services/conductor/backup_request.py` (create / withdraw / release rules, the box's view model); test `tests/test_backup_request_routes.py`, `tests/test_backup_request_view.py`.

**Produces:** `backup_request.create(cluster, vmid, *, run, comment, protect_days, actor, now) -> int` (raises `validate.Invalid`), `withdraw(...)`, `release(...)`, `box(cluster, vm, admin, now) -> dict`.

- [ ] Tests: admin only; refusals (cluster / datastore not active, excluded, no target, gone, open one); `night` only outside the night; box lines for waiting (reason), running, done protected / unprotected / local only, failed, expired; audit entries.
- [ ] Implement, check in the local preview at 1920 px, commit.

### Task 5: Docs and release

- [ ] `docs/user-docs-{de,en}.md`, `docs/admin-docs-{de,en}.md`, `README.md`, `docs/conductor-pbs-api.md`, `CHANGELOG.md`, `APP_VERSION = "v4.32.0"`.
- [ ] Ruff, full suite sharded and serially against a fresh Postgres, release script, both remotes, both pipelines.
