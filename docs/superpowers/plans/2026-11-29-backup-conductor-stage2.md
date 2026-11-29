# Backup conductor, stage 2 ("Maintenance") — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With a datastore switched to *active*, Sentinel itself runs prune, GC and verify on it — collision-free, restart-safe, with takeover/hand-back of the existing PBS jobs, an emergency prune job, a maintenance light per PBS and a global pause/stop. Backups and syncs still come from the existing jobs and are only observed.

**Architecture:** The pure planner stays the only place that decides. One cycle becomes *observe → plan on the real state → act for active switches → overlay the dry run → plan again → record for dry-run switches*; virtual and real never share a plan. All PBS writes live in one module (`pbs_write.py`), every task Sentinel starts is recorded in a table before the planner relies on it, and the executor is serialised by a Postgres advisory lock. Nothing is active until an admin flips a datastore through a server-side gate that re-checks readiness.

**Tech Stack:** Python 3.14, FastAPI, Jinja, plain JS, Postgres (psycopg), pytest; PBS 3.4+/4.x REST API.

**Spec:** `docs/superpowers/specs/2026-11-28-backup-conductor-design.md` (sections *Prune*, *Verify*, *Garbage collection*, *Emergency jobs*, *Pause, stop, continue*, *Maintenance status*, *Opt-in, dry run and takeover*, *Rights*, *Stages* item 2). ADR: `docs/adr/0006-*.md`.

## Global Constraints

- **Stage 2 writes to PBS only, and only for a datastore whose switch is `active`.** No write to PVE. No backup, no sync, no restore is started (stages 3–5). A cluster's switch stays `off | dry_run`.
- **One write module.** Only `app/services/conductor/pbs_write.py` may reference `api_send`; `tests/test_conductor_readonly.py` allow-lists exactly this file in addition to `api_client.py` and `restore_*`. Pure modules (`model`, `planner`, `settings`, `prefill`, `simulator`, `validate`) stay pure.
- **GC is never aborted** — not by stop, not by hand-back, not by maintenance. Verify is aborted only if Sentinel started it (`ours`).
- **Sentinel never deletes a job or a group.** Takeover *disables* and remembers; hand-back restores exactly what was remembered. Prune never removes the newest snapshot of a group and never prunes harder than the resolved retention.
- **Level-triggered, no step pointer.** After a restart or a crash between "started" and "stored", the next cycle must not start a second task (the running task is observed and occupies its slot).
- **Priorities and limits** as in the spec: backup > sync > verify > GC; one of verify/GC per datastore; prune never while GC runs and GC never while a prune runs; slow datastore: one heavy thing, verify with one read thread, aborted when a backup starts.
- **Retention chain** only through `settings.resolve_retention*`; a group of no known guest gets the namespace's daily default.
- **Verify on a datastore a sync writes into** must not rely on `ignore-verified` (the pulled manifest carries the source's state, and PBS filters by it at every scope, also for a single named snapshot): always `ignore-verified=false`, for one snapshot or for the group.
- Admin-only writes, every new write route in `tests/test_auth_roles.py`, every settings/switch change in the audit log with old → new.
- Migrations additive, numbered from **25**, idempotent. UI text via i18n keys in `de.json` and `en.json`. Box headings in the border (fieldset/legend), no underlined links, layouts checked at 375 / 1000 / 1920 px. Percentages whole and truncated; chart axes from 0.
- Public repo: invented names only (pve-berlin, pbs-frankfurt, example.com style) in code, tests, docs, seed, changelog.
- Implementers never push, tag or release. **Releases:** tasks 1–6 ship as `v3.40.x` (they change nothing on PBS); the first release in which a datastore can be `active` is **`v3.42.0`** (after task 12; stage 2 = v3.42.0 — v4.0 is reserved for full conduct, after stages 3–5).
- The builder never starts a restore run and never switches a production datastore to active; the pilot activation is the operator's click.

## Review Focus

1. **Sentinel's own finished task is not yet in the stored history** (hourly sync + 10 min cache): a second GC / verify / prune of the same thing must not start. → Task 3 (`own-task overlay`) tests.
2. **Datastore active while its cluster is in dry run:** a virtual backup must not block, abort or skip anything real. → Task 5 tests.
3. **PBS answers 403 / maintenance mode / timeout to a start call:** no retry storm; back-off per `(kind, datastore|group)`; the UI says why. → Tasks 4, 7, 8 tests.
4. **Crash between `POST` and storing the UPID:** next tick sees the running task (ours unknown → treated as foreign: occupies the slot, is not aborted). → Task 8 test.
5. **Hand-back after someone edited or deleted a remembered job on the PBS:** restore what still exists, report the rest, never fail half-way silently. → Task 9 tests.

---

### Task 1: API facts for stage 2 (read-only) and the fake PBS

**Files:**
- Create: `docs/conductor-pbs-api.md` (short fact sheet: endpoint, parameters, required privilege, answer shape, PBS version seen)
- Create: `tests/fake_pbs.py`
- Test: `tests/test_fake_pbs.py`

**Interfaces:**
- Produces: `FakePbs(host: str)` with `.request(method, path, data=None) -> Any` (raises `APIError` for 4xx like the client), `.calls: list[tuple[str, str, dict]]`, `.tasks` (running/finished, UPIDs in the real format `UPID:<node>:…`), `.jobs` (`prune`, `verify`, `sync` configs), `.datastores[store]` (`gc-schedule`, `maintenance-mode`, groups, snapshots), `.finish(upid, ok=True)`, `.deny(path_prefix)` (→ 403), `.patch(monkeypatch)` installing itself behind `api_client.api_send` and the GET helpers for that host.

- [ ] **Step 1:** From the PBS API schema (api-viewer JSON; download to the scratchpad if absent) record in `docs/conductor-pbs-api.md`, each with parameters and privilege: start GC (`POST /admin/datastore/{store}/gc`), GC status (`GET …/gc`: last run end, upid), verify (`POST …/verify`: `backup-type`, `backup-id`, `backup-time`, `ns`, `ignore-verified`, `outdated-after`, `read-threads`), prune group (`POST …/prune`: keep-*, `ns`, `dry-run`, `use-task`), abort task (`DELETE /nodes/{node}/tasks/{upid}`), job configs (`GET/PUT /config/prune/{id}`, `/config/verify/{id}`: is there a `disable` flag? `delete` of `schedule`?), datastore config (`PUT /config/datastore/{store}`: `gc-schedule`, `maintenance-mode`), create prune job (`POST /config/prune`), calendar-event syntax for "first at a given date, then daily".
- [ ] **Step 2:** Mark every fact *schema* or *seen live*. List the ones that still need a live look on the pilot as an operator checklist at the end of the file (read-only GETs only; no write on production in this task).
- [ ] **Step 3:** Write `tests/test_fake_pbs.py`: starting a GC returns a UPID and shows it in `GET /nodes/localhost/tasks?running=1` with worker type `garbage_collection`; `deny("/admin/datastore/a/gc")` raises `APIError` with status 403; `finish(upid)` moves it to the history; a prune with `dry-run=1` changes nothing; `PUT /config/prune/x` with `disable=1` is reflected by `GET`.
- [ ] **Step 4:** Implement `FakePbs` to make them pass. Run `pytest -q tests/test_fake_pbs.py` → PASS.
- [ ] **Step 5:** Commit `docs: PBS API facts for the conductor; test: fake PBS`.

### Task 2: Tables for own tasks, switches and takeover (migration 25)

**Files:**
- Modify: `app/db_core.py`, `app/db_migrations.py`, `app/db_conductor.py`
- Test: `tests/test_conductor_db.py`

**Interfaces — Produces (all in `app/db_conductor.py`, re-exported by `app.db`):**
- Table `conductor_tasks(id, pbs_host, store, ns, grp, kind, upid, started_at, ended_at, ok, detail, snapshot_time, keep jsonb)`; `upid` unique where not empty.
  - `record_own_task(*, pbs_host, store, ns="", grp="", kind, upid="", started_at, ended_at=None, ok=None, detail="", snapshot_time=None, keep=None) -> int`
  - `finish_own_task(task_id: int, *, ended_at: datetime, ok: bool, detail: str = "") -> None`
  - `list_own_tasks(since: datetime) -> list[dict]`; `own_upids(since: datetime) -> set[str]`; `open_own_tasks() -> list[dict]` (ended_at is null)
- Table `conductor_switches(scope, key, state, until, set_by, set_at)`, primary key `(scope, key)`; `scope ∈ {"global","pbs"}`, `state ∈ {"pause","stop","maintenance"}`.
  - `set_switch(scope: str, key: str, state: str, until: datetime | None, by: str) -> None`; `clear_switch(scope: str, key: str) -> None`; `list_switches() -> list[dict]`
- Table `conductor_takeover(id, pbs_host, store, kind, job_id, original jsonb, taken_at, restored_at)`; `kind ∈ {"gc_schedule","prune_job","verify_job","emergency_prune"}`.
  - `remember_takeover(pbs_host, store, kind, job_id, original: dict, at: datetime) -> int`; `list_takeover(pbs_host, store, *, open_only=True) -> list[dict]`; `mark_restored(takeover_id: int, at: datetime) -> None`
- Column `conductor_datastore.active_since TIMESTAMPTZ`; `conductor_decisions.task_id BIGINT`.
- `conductor_active() -> bool` (any datastore in mode `active`); `conductor_dry_run_active()` unchanged.

- [ ] **Step 1:** Tests: `test_own_task_roundtrip` (record → open → finish → listed with ok), `test_own_upid_is_unique` (second insert of the same upid raises), `test_switch_set_replace_clear`, `test_takeover_open_only_hides_restored`, `test_migration_25_is_idempotent` (run twice on a v3.39 schema with rows; rows unchanged).
- [ ] **Step 2:** Run → FAIL (functions missing).
- [ ] **Step 3:** Add the tables to `db_core.py`, migration 25 to `db_migrations.py`, the functions to `db_conductor.py`. The CHECK on `conductor_datastore.mode` already allows `active`.
- [ ] **Step 4:** Run `pytest -q tests/test_conductor_db.py` → PASS.
- [ ] **Step 5:** Commit `feat: conductor tables for own tasks, switches and takeover (migration 25)`.

### Task 3: The observer knows what Sentinel did and which switches are set

**Files:**
- Modify: `app/services/conductor/observer.py`, `app/services/pbs.py` (GET helpers only)
- Test: `tests/test_conductor_observer.py`

**Interfaces:**
- Consumes: Task 2 functions.
- Produces:
  - `Task.ours` is `True` iff the task's UPID is in `db.own_upids(now - 35 d)`.
  - **Own-task overlay** on the state before it is returned: for every own task that ended OK and is newer than what the stored history shows — GC → `Datastore.last_gc_end`; prune → `State.last_prune[group]`; verify → the verified snapshots of that group get `verified = ended_at` (on this PBS). An own task that failed feeds `not_before` like a foreign failure.
  - `State.global_pause_until`, `State.global_stopped`, `State.pbs_maintenance[host]` from `db.list_switches()` (expired `until` = not set).
  - `Datastore.known = False` while the PBS reports the datastore in `maintenance-mode` (new GET helper `pbs.fetch_datastore_maintenance(conn) -> dict[str, str]`), reason in `observer.unreadable()`.
  - `Datastore.last_gc_end` also from `pbs.fetch_gc_status(conn, store) -> datetime | None` when the stored history has no GC (cached with the stored part).
  - **Provenance mismatch:** an own verify ended OK more than 2 listings ago and the group's snapshot is still not `verified` here → `not_before[("verify", group)] = now + 24 h` and one log line `conductor: verify provenance mismatch <group>`; exposed as `Observation.verify_mismatch: frozenset[GroupKey]`.
  - New in `not_before`: key `("gc", (host, store, "", ""))` after a failed GC (same back-off ladder as verify).

- [ ] **Step 1:** Tests (fixtures in the file's existing style): `test_a_running_task_with_an_own_upid_is_ours`; `test_an_own_gc_that_just_ended_moves_last_gc_end` (history empty, own task ended 5 min ago); `test_an_own_prune_moves_last_prune`; `test_an_own_verify_marks_the_groups_snapshots_verified_here`; `test_a_failed_own_gc_sets_a_gc_backoff`; `test_switches_reach_the_state` (global pause with until, global stop, pbs maintenance, expired one ignored); `test_a_datastore_in_maintenance_mode_is_not_known`; `test_groups_in_nested_namespaces_below_a_route_destination_are_offsite_groups` (route to `off/site`, group in `off/site/sub`); `test_verify_that_never_shows_up_is_a_provenance_mismatch`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. Own tasks are read every tick (not behind `STORED_TTL_S`). The two new GET helpers go in `pbs.py` and through `_pbs_get_payload`.
- [ ] **Step 4:** `pytest -q tests/test_conductor_observer.py tests/test_conductor_readonly.py` → PASS.
- [ ] **Step 5:** Commit `feat: observer — own tasks, switches, datastore maintenance mode, GC status`.

### Task 4: The planner's actions carry what the executor needs

**Files:**
- Modify: `app/services/conductor/model.py`, `planner.py`, `simulator.py`
- Test: `tests/test_conductor_planner*.py`, `tests/test_conductor_scenarios.py`

**Interfaces — Produces:**
- `Datastore.pull_namespaces: frozenset[str]` (namespaces a sync writes into; observer fills it from the routes — one definition of "pull target", per namespace) and `State.retention: Mapping[GroupKey, Mapping[str, int]]` (resolved keep per group, filled by the observer through `settings.resolve_retention`).
- `Action` gains: `snapshots: tuple[datetime, ...] = ()` (verify: explicit snapshot times, empty = whole group), `ignore_verified: bool = True`, `outdated_after_days: int | None = None`, `read_threads: int | None = None`, `keep: Mapping[str, int] | None = None` (prune).
- Rules: `start_verify` on a namespace not in `pull_namespaces` → one task for the whole group, `ignore_verified=True`, `outdated_after_days = d.verify_recheck_days` (all open snapshots of the group in one task: PBS remembers verified chunks within a task, so shared chunks are read once). On a namespace in `pull_namespaces` (`ignore-verified` cannot be trusted there): always `ignore_verified=False` (PBS applies the `ignore-verified` filter at every scope, also to a single named snapshot, and skips it silently); **exactly one** snapshot not verified here → `snapshots = (that one,)`; **two or more** → `snapshots = ()` (one group task, every chunk once — never one task per snapshot). On a slow datastore `read_threads=1`. `prune` carries `keep`; a group without a resolved retention is **not** pruned (reason logged by the executor, never a default invented in the planner).
- `_gc_due` respects `not_before[("gc", ds)]`. A snapshot whose last verification failed (`Observation.verify_failed`) is not planned again before 7 days (`VERIFY_FAILED_RETRY_DAYS = 7`), so a known-bad snapshot is not re-verified every day.

- [ ] **Step 1:** Tests: `test_verify_on_a_pull_namespace_with_one_open_snapshot_names_it`; `test_verify_on_a_pull_namespace_with_several_open_snapshots_is_one_group_task_not_ignoring_verified`; `test_verify_on_a_backup_namespace_uses_outdated_after`; `test_verify_on_a_slow_datastore_reads_with_one_thread`; `test_prune_carries_the_groups_retention`; `test_a_group_without_retention_is_not_pruned`; `test_gc_respects_its_back_off`; `test_a_failed_verification_waits_seven_days`. Scenario invariant added: no `prune` action without `keep`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; the simulator's World fills the new fields so all scenarios keep running.
- [ ] **Step 4:** `pytest -q tests/test_conductor_planner*.py tests/test_conductor_scenarios.py tests/test_conductor_readonly.py` → PASS.
- [ ] **Step 5:** Commit `feat: planner — verify and prune actions carry their parameters; GC back-off`.

### Task 5: One cycle, two plans — real and dry run never mix

**Files:**
- Create: `app/services/conductor/engine.py`
- Modify: `app/services/conductor/dryrun.py`, `app/web/sync.py`, `app/db_conductor.py`
- Test: `tests/test_conductor_engine.py`, `tests/test_conductor_dryrun.py`

**Interfaces:**
- Consumes: observer (Task 3), planner (Task 4).
- Produces:
  - `engine.tick(now: datetime, act: Callable[[list[Action], Observation, datetime], None] | None = None) -> None`: returns at once unless `db.conductor_dry_run_active() or db.conductor_active()`; takes `pg_try_advisory_lock(CONDUCTOR_LOCK_ID)` on its own connection for the whole tick (not acquired → return, log once); `obs = observer.observe_full(now)`; `real = plan(obs.state)` → `engine.active_actions(real, obs.state)` (start/prune/abort whose datastore is `active`; cluster-gated kinds never; an abort only for a real UPID) → `act(...)` if given; then `dryrun.record(obs, now)` (the former body of `dryrun.tick` from the overlay on).
  - `dryrun.overlay`, `dryrun.timeline` and `db.list_running_decisions` consider only rows with `mode = 'dry_run'`.
  - `engine.active_actions(actions, state) -> list[Action]`; `engine.CONDUCTOR_LOCK_ID: int`; `engine.last() -> tuple[Observation, list[Action]] | None` (the last tick's observation and real plan, kept in memory under a lock, for the light in Task 6).
  - `sync.conductor_tick` calls `engine.tick(now, act=None)` until Task 8 wires the executor.

- [ ] **Step 1:** Tests: `test_nothing_runs_without_a_switch`; `test_dry_run_only_still_records_decisions` (existing dry-run tests keep passing through `engine.tick`); `test_active_datastore_with_dry_run_cluster` — a virtual backup is running on the datastore in the overlay, the real plan still contains `start_gc`/`start_verify` for the active datastore, and `act` is never given an action with a `virtual:` UPID; `test_a_virtual_backup_does_not_abort_a_real_slow_verify`; `test_cluster_kinds_are_never_acted_on`; `test_second_tick_without_the_lock_does_nothing` (hold the advisory lock on another connection).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest -q tests/test_conductor_engine.py tests/test_conductor_dryrun.py tests/test_conductor_timeline*.py` → PASS.
- [ ] **Step 5:** Commit `feat: conductor engine — real plan and dry-run plan are separate, one tick at a time`.

### Task 6: Maintenance light per PBS and drift guard (read-only)

**Files:**
- Create: `app/services/conductor/light.py`, `templates/_conductor_light.html`
- Modify: `app/services/conductor/page.py`, `templates/_topology.html`, `app/services/conductor/readiness.py`, `static/style.css`, `app/i18n/*.json`
- Test: `tests/test_conductor_light.py`, `tests/test_conductor_readiness.py`, `tests/test_conductor_page.py`

**Interfaces — Produces:**
- `light.pbs_light(state: State, plan: list[Action], host: str, now: datetime) -> Light` with `Light(color: "green"|"yellow"|"red", lines: tuple[LightLine, ...], free_from: datetime | None)`; `LightLine(kind, what, since, cost_key)`. Rules verbatim from the spec: green = nothing running and nothing due within the next hour; yellow = only verify group / prune / backup; red = sync (also when another PBS pulls **from** this one), GC (with runtime; cost "abort loses everything"), restore.
- A dot with the colour at each registered PBS box of the diagram (text label next to it, not colour alone); click opens the lines.
- **Drift guard:** `readiness` gets the kind `foreign_duties` (per datastore in dry run or active: enabled prune/verify jobs and a GC schedule that do not carry Sentinel's mark `MARK = "backup-sentinel"` in their comment). For a datastore in `active` it is a ✗, in dry run an info row.
- The readiness summary `N/M` no longer counts info rows.

- [ ] **Step 1:** Tests: one per colour rule (`test_green_…`, `test_yellow_for_verify_prune_backup`, `test_red_for_sync_gc_restore`, `test_red_when_another_pbs_pulls_from_it`, `test_due_within_the_hour_is_not_green`); `test_foreign_duties_missing_on_active_info_on_dry_run`; `test_info_rows_are_not_counted`; page test: the dot has a text label and an aria-label.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; no new API read (state and plan come from the last tick, kept by `engine` as `engine.last() -> tuple[Observation, list[Action]] | None`).
- [ ] **Step 4:** Tests PASS; controller checks the diagram at 375 / 1000 / 1920 px.
- [ ] **Step 5:** Commit `feat: maintenance light per PBS; drift guard for prune/verify/GC schedules`.

**→ Release `v3.40.0` after tasks 1–6 (nothing writes yet).**

### Task 7: The one write module

**Files:**
- Create: `app/services/conductor/pbs_write.py`
- Modify: `tests/test_conductor_readonly.py` (allow-list exactly this file)
- Test: `tests/test_conductor_pbs_write.py`

**Interfaces — Produces (each takes the PBS connection dict; all use `api_send` with `timeout=20`, no retry; raise `APIError`):**
- `start_gc(conn, store: str) -> str` (UPID)
- `start_verify(conn, store: str, ns: str, group: str, *, ignore_verified: bool, outdated_after_days: int | None, read_threads: int | None, snapshot: datetime | None = None) -> str`
- `prune_group(conn, store: str, ns: str, group: str, keep: Mapping[str, int]) -> list[dict]` (synchronous; refuses with `ValueError` when `keep` is empty or all zero)
- `abort_task(conn, upid: str, *, auth_id: str) -> None` (refuses a UPID of another auth-id)
- `set_job_disabled(conn, kind: Literal["prune","verify"], job_id: str, disabled: bool, *, schedule: str | None) -> None` (the variant Task 1 found: `disable` flag, or removing/restoring the schedule)
- `set_gc_schedule(conn, store: str, schedule: str | None) -> None`
- `create_prune_job(conn, job_id: str, store: str, ns: str, schedule: str, keep: Mapping[str, int], comment: str) -> None`; `set_job_schedule(conn, kind, job_id, schedule: str) -> None`; `delete_own_job(conn, kind, job_id: str) -> None` — refuses unless the job's comment carries `MARK`.

- [ ] **Step 1:** Tests against `FakePbs`: exact method/path/parameters of each call (group `vm/100` → `backup-type=vm`, `backup-id=100`; root namespace sends no `ns`); `test_prune_refuses_an_empty_retention`; `test_delete_refuses_a_job_without_the_mark`; `test_a_403_is_an_APIError_with_status`; readonly scan: `test_only_pbs_write_may_send` (a stray `api_send` in `observer.py` source is reported).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_conductor_pbs_write.py tests/test_conductor_readonly.py` → PASS.
- [ ] **Step 5:** Commit `feat: conductor — the one module that writes to PBS`.

### Task 8: The executor

**Files:**
- Create: `app/services/conductor/executor.py`
- Modify: `app/web/sync.py` (`engine.tick(now, act=executor.act)`), `app/services/notifications.py`
- Test: `tests/test_conductor_executor.py`

**Interfaces:**
- Consumes: Tasks 2, 5, 7.
- Produces: `executor.act(actions: list[Action], obs: Observation, now: datetime) -> None`:
  - per action, resolve the PBS connection by host (any registration of that physical host with a token); none → decision row with `ended=True`, reason `no_connection`;
  - **start_gc / start_verify:** call, then `db.record_own_task(...)` with the UPID and a `conductor_decisions` row (`mode="active"`, `task_id`); `action.snapshots` holds at most one snapshot (Task 4) → `snapshot=` of the verify call; empty → the whole group in one task;
  - **prune:** call, `record_own_task(kind="prune", ended_at=now, ok=True, keep=action.keep)`;
  - **abort:** only if `obs.state` shows the UPID running, it is ours, and its kind is not `gc`;
  - **failure:** `record_own_task(ok=False, ended_at=now, detail=<short reason>)` so the observer's back-off applies next tick; an `APIError` 403 additionally invalidates the readiness cache; never raises (one action's failure does not stop the others);
  - **close own tasks:** `executor.settle(obs, now)` at the start of `act`: every `open_own_tasks()` row whose UPID is no longer running gets `finish_own_task` with the result from the PBS task status (`GET /nodes/{node}/tasks/{upid}/status`, read helper in `pbs.py`);
  - **global stop** (`state.global_stopped`): the planner already plans nothing; the executor aborts own running verifies once (never GC);
  - notifications through the existing system: `notify_conductor(kind, subject, detail)` for a failed GC, a verify that found a corrupt snapshot, a provenance mismatch, an overdue GC (2 × interval).

- [ ] **Step 1:** Tests with `FakePbs` + DB: `test_start_gc_records_upid_before_returning`; `test_verify_with_one_snapshot_passes_backup_time_and_without_verifies_the_group`; `test_prune_is_recorded_with_its_keep`; `test_abort_only_own_non_gc_tasks`; `test_a_403_backs_off_and_does_not_stop_other_actions`; `test_crash_between_post_and_record` (PBS has the running GC, `conductor_tasks` empty → next tick starts no second GC, and the foreign-looking GC is not aborted); `test_settle_closes_finished_tasks_with_their_result`; `test_global_stop_aborts_own_verify_but_not_gc`; an end-to-end night: 3 ticks with `engine.tick(act=executor.act)` on a fake PBS → prune of the freshly backed-up groups, then one verify, GC only when nothing heavy runs, nothing started twice.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_conductor_executor.py tests/test_conductor_engine.py` → PASS.
- [ ] **Step 5:** Commit `feat: conductor executor — prune, GC and verify are started, recorded and settled`.

### Task 9: Activate, take over, hand back

**Files:**
- Create: `app/services/conductor/takeover.py`
- Modify: `app/services/conductor/validate.py` (`DATASTORE_MODES = ("off","dry_run","active")`; cluster modes unchanged), `app/web/routes_conductor.py`, `app/services/conductor/readiness.py`, `templates/_conductor_datastore.html`, `static/js/conductor.js`, i18n
- Test: `tests/test_conductor_takeover.py`, `tests/test_conductor_routes.py`, `tests/test_auth_roles.py`

**Interfaces — Produces:**
- `readiness.check_datastore(pbs_host: str, store: str, *, fresh: bool = True) -> list[Check]`: PBS reachable, all tasks listed, version ≥ 3.4, token rights for this datastore (`Datastore.Modify`, `Datastore.Verify`, `Sys.Audit`, job-config rights found in Task 1), every namespace's retention resolves, not in maintenance mode, the datastore is in dry run since ≥ 24 h (`MIN_DRY_RUN_HOURS = 24`).
- `takeover.take(pbs_host, store, by: str, now) -> TakeResult`: refuses (`TakeResult.refused: list[Check]`) on any ✗ or ? of `check_datastore`; else, in this order: remember + disable each enabled prune job and verify job of the datastore and its GC schedule (`db.remember_takeover` **before** each write); adopt each prune job's keep values as the namespace's daily default where the namespace has none; create the emergency prune jobs (Task 10); `set_conductor_datastore(mode="active", active_since=now)`; audit `conductor.activate` old → new with the list of what was disabled. A write that fails mid-way: stop, leave mode unchanged, report exactly what was already disabled (it stays remembered, so "hand back" undoes it).
- `takeover.hand_back(pbs_host, store, by, now) -> HandBackResult`: mode → `dry_run` first (so nothing new starts); abort own running verifies (not GC); restore every open takeover row (`mark_restored`), remove Sentinel's emergency prune jobs; a remembered job that no longer exists or was changed on the PBS is reported in `HandBackResult.skipped` and marked restored; audit `conductor.hand_back`.
- Routes (admin): `POST /conductor/datastore/activate`, `POST /conductor/datastore/hand-back` (form: `pbs`, `store`, `next`); the ordinary datastore form can no longer set `mode=active` (400).
- Datastore dialog: with mode dry run a button *Aktiv schalten …* opening a confirm box that lists the fresh checklist and exactly which jobs will be disabled; with mode active a button *Zurückgeben …* listing what will be re-enabled.

- [ ] **Step 1:** Tests: `test_take_refuses_on_a_missing_right` (nothing written, `FakePbs.calls` has no PUT/POST); `test_take_disables_remembers_and_switches` (order: remember row exists before the PUT); `test_take_adopts_the_prune_jobs_retention_only_where_none_is_set`; `test_take_stopping_half_way_can_be_handed_back`; `test_hand_back_restores_exactly_what_was_disabled`; `test_hand_back_reports_a_job_that_is_gone`; `test_hand_back_never_aborts_a_gc`; `test_the_datastore_form_cannot_set_active`; role-table rows for both routes; audit entries name old and new mode.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** tests PASS; controller checks the dialog at 375 / 1000 / 1920 px.
- [ ] **Step 5:** Commit `feat: a datastore is switched to active through a checked takeover, and handed back`.

### Task 10: Emergency prune jobs (dead-man's switch)

**Files:**
- Create: `app/services/conductor/emergency.py`
- Modify: `app/services/conductor/executor.py` (push once per tick, independent of a successful plan), `app/services/conductor/takeover.py`
- Test: `tests/test_conductor_emergency.py`

**Interfaces — Produces:**
- `emergency.job_id(store: str, ns: str) -> str` (stable, ≤ 32 chars, prefix `bs-emg-`); comment `backup-sentinel emergency prune — do not edit` (`MARK` inside).
- `emergency.keep_for(namespace_rows, guests) -> dict[str, int]`: per keep option the **maximum** over the namespace defaults (daily, weekly, offsite as applicable) and every guest override writing into it — never harder than Sentinel itself.
- `emergency.schedule(last_alive: datetime, tz) -> str`: first fire `last_alive + 7 days`, then daily, in the calendar-event form Task 1 established.
- `emergency.push(now) -> None`: for every active datastore and namespace, create the job if missing, else `set_job_schedule` only when the wanted schedule string differs (at most one write per job per day) and update keep when it changed; errors are logged once per job and never stop the tick. Called from `sync.conductor_tick` **before** `engine.tick`, in its own try.
- **Return:** `emergency.fired_since(history, last_alive) -> list[dict]` → one notification "emergency prune ran from … to …" and the runs count as `last_prune` for all groups of **that namespace only** (observer: prune-job attribution by the job's `ns`).

- [ ] **Step 1:** Tests: `test_keep_is_the_most_generous`; `test_schedule_first_fires_seven_days_after_the_last_sign_of_life`; `test_push_writes_once_a_day` (two pushes the same day → one PUT); `test_push_survives_an_unreachable_pbs`; `test_push_runs_even_when_the_observer_raises`; `test_an_emergency_run_marks_only_its_namespace_pruned`; `test_hand_back_removes_only_marked_jobs`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** tests PASS.
- [ ] **Step 5:** Commit `feat: emergency prune job per namespace, pushed while Sentinel is alive`.

### Task 11: Global pause / stop / continue and "prepare for maintenance" per PBS

**Files:**
- Modify: `app/web/routes_conductor.py`, `templates/_conductor_run.html`, `templates/_conductor_light.html`, `templates/base.html` (state marker at the *Backup* nav item), `static/js/conductor.js`, i18n, `tests/test_auth_roles.py`
- Test: `tests/test_conductor_routes.py`, `tests/test_conductor_engine.py`

**Interfaces — Produces:**
- Routes (admin, audited old → new): `POST /conductor/pause` (`minutes` 15–1440), `POST /conductor/stop`, `POST /conductor/continue`; `POST /conductor/pbs/maintenance` (`pbs`, `minutes` default 120, max 1440), `POST /conductor/pbs/continue`.
- Semantics: **pause** — nothing new starts, running tasks finish, emergency jobs keep being pushed, ends at `until`; **stop** — nothing new, own running verifies aborted (never GC), `emergency.push` is **skipped** so the emergency jobs take over, until "continue"; **prepare for maintenance** — nothing new on that PBS (as source or target), running tasks finish, push continues, the light panel says "free from …" (best effort: the longest running estimate) and "free now" when nothing runs.
- UI: in the *Dry run / Run* box header a status line with the three buttons (only what applies is shown); at the PBS light panel *Wartung vorbereiten* / *Weiter*; the *Backup* nav item carries the marker `running | paused | stopped | emergency` with an aria-label.

- [ ] **Step 1:** Tests: route validation and role table; `test_pause_expires_by_itself`; `test_stop_skips_the_emergency_push_and_pause_does_not`; `test_maintenance_holds_only_that_pbs`; `test_stop_aborts_own_verify_once_not_gc`; nav marker rendered for each state.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** tests PASS; controller checks at 375 / 1000 / 1920 px.
- [ ] **Step 5:** Commit `feat: global pause, stop and continue; prepare a PBS for maintenance`.

### Task 12: Rights, timeline of real runs, documentation → v3.42.0

**Files:**
- Modify: `scripts/pbs-bootstrap.sh` (mode `--conductor`: adds exactly the privileges of `docs/conductor-pbs-api.md` to the existing token's role; prints what it changed; idempotent), `app/services/conductor/timeline_view.py` + `templates/_conductor_run.html` (own real tasks drawn solid with a small "S" mark and their result; dry-run hatching only for switches still in dry run), `README.md`, `docs/` admin + user guide (de + en), `docs/adr/0006-*.md` (status: stage 2 active; what is written and what is never done), `CHANGELOG.md`
- Test: `tests/test_bootstrap_scripts.py` (or the existing script test), `tests/test_conductor_timeline*.py`

- [ ] **Step 1:** Tests: the script in `--conductor --dry-run` prints the ACL lines for `Datastore.Modify`, `Datastore.Verify`, `Sys.Audit` and nothing else; timeline: an own finished GC is a solid bar with `ours=True`, a failed own verify is red, a datastore in active shows no hatched bars.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** full suite + ruff → PASS.
- [ ] **Step 5:** Docs: what "active" does and does not do, the takeover checklist, hand-back, emergency prune, pause/stop, the light, the experimental mark; changelog under `## [v3.42.0]` leading with the reversal of "production is read-only" (opt-in per datastore).
- [ ] **Step 6:** Commit `feat: conductor rights bootstrap, real runs in the timeline, docs for v3.42.0`.

**→ Release `v3.42.0` (stage 2 = v3.42.0; v4.0 = full conduct, after stages 3–5). Then, with the operator: run `pbs-bootstrap.sh --conductor` on the pilot PBS, tick off the live checklist of Task 1, and the operator activates the first datastore.**

---

## Amendments after the live look (2026-11-29, PBS 4.2.x; binding for tasks 7–12)

Facts: `.superpowers/sdd/2026-11-29-backup-conductor-stage2/live-facts.md` (also folded into `docs/conductor-pbs-api.md` by Task 7).

- **A1 (Task 7).** Update the fact sheet and `tests/fake_pbs.py` to the live facts first: systemd-style UPID escaping, `prunejob`/`verificationjob` worker types and ids, verify worker id in the root namespace, single-digit-hour calendar strings, pulled snapshots with and without `verification`. Worker ids are never parsed out of a UPID. Verify and sync jobs are disabled by removing the schedule (`delete=schedule`), prune jobs by `disable=1`.
- **A2 (Tasks 2/8).** Migration 26: `conductor_tasks.pbs_connection_id BIGINT` — the connection that started the task. Abort and status go through the same connection (PBS lets only the starting auth-id abort without `Sys.Modify`); if that connection is gone, the task is not aborted and is settled as foreign.
- **A3 (Task 9, retention at takeover).**
  - New explicit namespace state **"do not prune"** (`conductor_namespace.no_prune BOOLEAN`, migration 27; shown and editable in the retention grid as a checkbox per namespace). It resolves to *no retention* (never to a default). A prune job without any `keep-*` is adopted as "do not prune".
  - A prune job without `ns` covers every namespace of its store: its keep values are adopted for EVERY namespace of the store that has no own setting, for BOTH cadences (daily and weekly rows) — today's jobs know one retention for all guests.
  - The takeover checklist compares, per namespace, Sentinel's resolved retention (daily and weekly) with the job it replaces. Where Sentinel would keep LESS in any keep option (or prune where the job did not), the row is ✗ "stricter than today's job" and the takeover refuses, unless the admin ticks an explicit per-namespace confirmation in the confirm box (audited).
  - With more than one prune job covering a namespace, the most generous value per keep option is adopted.
- **A4 (Tasks 9/12, rights).** PBS has only built-in roles; `Datastore.Modify` exists only in **`DatastoreAdmin`**. The conductor's token needs `DatastoreAdmin` on `/datastore/<store>` of each conducted datastore (not on `/`). `pbs-bootstrap.sh --conductor <store>…` grants exactly that; readiness names the role; the docs and the confirm box say plainly that this role could also delete snapshots and groups, and that Sentinel has no call that does.
- **A5 (Task 10).** A prune JOB run (`worker_type prunejob`, worker id = store only) is attributed through the job configuration: it marks the groups of the namespaces its job covers as pruned; with more than one prune job on the store, a run marks nothing. The emergency prune job's schedule is the calendar date `YYYY-MM-DD HH:MM` of *last sign of life + 7 days*, pushed forward once a day while Sentinel is alive (no single calendar expression says "from a date, then daily"). Accepted limitation, stated in the docs: without Sentinel the emergency prune fires ONCE, 7 days after the last sign of life, not daily. Task 10 may use a day range (`YYYY-MM-DD..31 HH:MM`) instead if the fake accepts it and the operator confirmed the expression by hand in the PBS GUI.
- **A6 (Task 12, docs + UI hint).** Groups of guests set to "no backup", of templates and of guests without a resolvable target are not pruned by Sentinel; the retention block shows a muted line with their count per namespace.
- **A7 (new Task 10b, operator request 2026-11-29: "protected backups must be protected offsite too").** A sync does not carry PBS's `protected` flag (seen live). Sentinel makes the offsite copy follow the source:
  - **Rule:** for every guest with an offsite target, a snapshot that is `protected` on the backup target and whose copy (same group, same backup time) exists on the offsite namespace unprotected → Sentinel protects the copy. Sentinel removes a protection only if it set it itself (recorded in `conductor_tasks`, kind `protect`) AND the source snapshot still exists and is no longer protected. A source snapshot that is gone leaves the copy protected. Protections a human set offsite are never touched.
  - **Gate:** a datastore duty of the OFFSITE datastore (its switch: dry run records "would protect", active does it). Cheap, never blocked by GC/verify/sync, never aborted; at most 20 per datastore per tick.
  - **Pieces:** migration 28 `pbs_snapshots.protected BOOLEAN` filled by the hourly snapshot sync; `Snap.protected: bool = False` (observer); planner actions `protect` / `unprotect` with `snapshots=(time,)` (pure; World models the flag and that a pull does not copy it); `pbs_write.set_protected` (Task 7); executor records kind `protect` with `snapshot_time`; observer overlays an own successful protect until the next listing shows it.
  - **What it cannot do (stage 2):** a protected source snapshot that has NO offsite copy (the weekly sync transfers only the newest verified snapshot) is not pulled — a PBS pull cannot fetch one chosen older snapshot. Such snapshots are listed as a warning "geschützt an der Quelle, keine Offsite-Kopie" in the readiness box (info in dry run, ✗-free warning row in active) and raise one notification each. Fetching them is a stage-4 topic.
  - **Tests:** protected at source + unprotected copy → `protect`; already protected → nothing; Sentinel-set protection + source unprotected → `unprotect`; human-set offsite protection + source unprotected → nothing; source snapshot gone → nothing; no copy → warning row, no action; guest without offsite → nothing; dry-run datastore records, active datastore acts; a protect is never an `abort` target and never counts as heavy.
- **A8 (new Task 9c, operator 2026-11-29: "die PVE-Nodes prunen unkontrolliert selbst").** PVE prunes a guest's group on the PBS right after each vzdump when the PVE storage or the backup job carries a retention (`prune-backups` / legacy `maxfiles`; seen live as `prune` tasks of the PVE storage's PBS user). These prunes bypass Sentinel: they run whenever a backup ends (also during a GC), with PVE's own keep values — also in a namespace Sentinel was told not to prune, and possibly stricter than what the takeover adopted from the PBS prune job. Stage 2 does not write to PVE, so:
  - **Read (already available):** `/storage` (`prune-backups`, `maxfiles` per PBS storage) and `/cluster/backup` (`prune-backups` per job) of every cluster that backs up into the datastore. A job-level value overrides the storage's for that job's guests. `keep-all=1` = PVE does not prune.
  - **Takeover checklist, one row per (cluster, storage or job) that prunes into the datastore:** ✗ "PVE prunt hier selbst: <cluster> · Storage/Job <id> · <keep …>" with the instruction where to set "Keep all" in PVE. The takeover refuses unless the admin ticks an explicit confirmation per row ("PVE prunt weiter selbst – Sentinels Aufbewahrung gilt dort nur zusätzlich"), audited. Rows are re-read fresh at POST time.
  - **Retention preview:** per namespace a third line "PVE heute zusätzlich: <keep>" next to the PBS job's and Sentinel's, and the hint that removing PVE's retention makes the adopted retention the only one (possibly keeping MORE than today when PVE's was the stricter one) — the admin may adopt PVE's values for the namespace with one click before confirming.
  - **Drift guard (readiness, cluster checklist):** for a datastore that is active: ✗ per PVE storage/job that (still or again) carries a retention for it; for a namespace set to "do not prune" it says explicitly that PVE prunes it anyway.
  - **Observer:** a `prune` task not started by Sentinel on an active datastore keeps counting as a prune of that group (as today) — nothing changes there.
  - No write to PVE in stage 2; "fix on click" is stage 3 (needs `Datastore.Allocate`/`Sys.Modify`).
- **A9 (operator 2026-11-29, refines A8: "warn me now already; show which rule is decisive; if a human switches it on again, warn and offer a button to switch it off").** Two tasks, both in v3.42.0:
  - **Task 9c — warning and comparison, read-only, independent of any switch.** For every cluster, whatever its conductor mode: where a PBS storage or a backup job carries a PVE retention, the cluster page shows a warning box "PVE prunt selbst" (Run tab, above the retention block; a marker at the tab; one line on the start page's cluster card when present) listing per storage/job: its keep values, which guests it covers, and the COMPARISON per affected namespace against the other rules in force there — the enabled PBS prune job(s) and, where set, Sentinel's resolved retention: for each keep option who is stricter, and a verdict in words: "PVE ist die ausschlaggebende Regel" (PVE keeps less than every other rule in at least one option that decides: its snapshots are the first to go), "PVE ist lascher – die PBS-Regel entscheidet", "gleich", or "nicht vergleichbar (verschiedene Optionen): beide gelten, es bleibt nur, was beide behalten". The comparison logic is pure (extend `job_retention.py`: `decisive(rules) -> verdict`), tested with keep-last vs keep-daily mixes. Also feeds the takeover checklist rows and the drift guard of A8. Admin and operator see the box; viewers see the marker only.
  - **Task 9d — the button "In PVE abstellen" (first write to PVE, narrow).** New module `app/services/conductor/pve_write.py` (the read-only scan allow-lists exactly this second writer; it may call only `PUT /storage/{id}` and `PUT /cluster/backup/{id}`, and only with the single parameter `prune-backups=keep-all=1` or the remembered original value / `delete=prune-backups` on restore; it reads the object first and sends PVE's `digest`). Admin-only route with a confirm box that states the consequence in numbers per namespace ("danach gilt nur noch: <rule>; das behält mehr / gleich viel wie heute"), audited old → new; the original value is remembered (table `conductor_takeover`, kind `pve_retention`, keyed by cluster + storage/job) and offered for restore ("PVE-Aufbewahrung wiederherstellen"), also listed at hand back (restore is offered, not automatic — a datastore handed back gets its PBS jobs back; whether PVE's own prune should return is the admin's choice in the same dialog). Rights: `proxmox-bootstrap.sh --conductor` adds `Datastore.Allocate` on `/storage` and `Sys.Modify` on `/` to Sentinel's PVE role (custom roles exist in PVE), `--revoke` removes them; readiness names what is missing and the button is disabled with that reason until the right is there. Fake PVE for tests (`tests/fake_pve.py`, minimal: storage and backup-job config with digest). The constraint "no write to PVE in stage 2" is relaxed to exactly this module and these two calls; nothing else changes on PVE.

## Not in this plan (later stages)

Stage 3: backups per guest, retry, emergency backup jobs, per-cluster pause/stop, node maintenance, "back up now", cluster takeover (needs: a fresh uncached vzdump check before each start; jobs without all/vmid/pool = all guests; the node-set of the progress cache). Stage 4: pulls per guest, windows, emergency sync jobs (needs: routes with an unregistered source PBS, removal of dead auto routes, `sync_est_s` per group). Stage 5: restore tests in the planner, conductor activity in the reports.
