# Backup conductor, stage 5 ("Restore tests in the planner, conductor activity in the reports") — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A queued restore test whose source datastore is conducted by Sentinel starts only when the planner allows it (no GC there, on a slow datastore nothing else heavy, no stop/pause/PBS maintenance), every duty sees a running restore test as a running task, the dry run/timeline/light/restore page show why a test waits, and the existing reports list what Sentinel ran itself.

**Architecture:** The planner stays the only place that decides: a pure section judges every known queued restore test (`RestoreVerdict`) between syncs and verifies and lets the first startable one occupy its datastore. The existing restore queue keeps doing the restore; its `drain()` asks one new gate (`conductor/restore_gate.py`) as its LAST check before `execute` — the gate answers from the last conductor tick in memory (no API call) and can only say "wait", never "start". The observer adds a running restore run (from `restore_runs`, while it still reads from the PBS) as a `restore` task. Reports read a new pure summariser (`services/conductor_report.py`) over own tasks, a daily roll-up of the executor's/gate's decisions (migration 38) and the audit log.

**Tech Stack:** Python 3.14, FastAPI, Jinja, plain JS, Postgres (psycopg), pytest, WeasyPrint (NIS2 PDF).

**Spec:** `docs/superpowers/specs/2026-11-28-backup-conductor-design.md` — *Resources and limits*, *Priorities*, *Prune* ("skipped for a group whose restore test is running"), *Maintenance status* (restore = red), *Manual actions* ("Automatic restore tests go through the planner: they wait for a moment when their source datastore has no GC running and, on slow datastores, nothing else heavy, and never start on a PBS in maintenance"), *Notifications* (summary into the existing reports), *Stages* item 5. Model for style and rules: `docs/superpowers/plans/2026-11-29-backup-conductor-stage2.md` incl. amendments. Live facts: `.superpowers/sdd/2026-11-29-backup-conductor-stage5/live-facts-needed.md` (none blocks a task).

## Global Constraints

- **HARD RULE (operator): nothing in this stage ever starts a restore test that the existing rules would not have started.** The gate is the last check in `restore_orchestrator.drain()` and can only add a `continue`. No manual restore start is added or offered (the existing "Jetzt testen"/↻ buttons stay as they are). **Tests never start a real restore:** every drain test patches `restore_worker.execute`.
- **The exact gating rule:** a queued run is HELD iff (a) its trigger is `scheduled`, (b) its source datastore — `plan.source` resolved to `(pbs_host, store)` through `backup_location.match_pbs_connection` + `job_view.pbs_host` — has conductor mode **`active`** read fresh from the database at that moment, and (c) the gate's verdict is "wait". Mode `dry_run`: the verdict is recorded ("würde warten"), the run starts as today. Mode `off`, an unresolved source, or no datastore in dry run/active at all (`not (db.conductor_active() or db.conductor_dry_run_active())` — checked first, nothing else runs): the queue behaves exactly as today. A `manual` run is never held; on an active datastore its verdict is recorded as "startet trotz …" (spec: manual restore = warning, allowed).
- **Fail closed only where gated:** for an `active` source datastore, a missing or stale tick (`engine.last()` None or its `state.now` older than `GATE_MAX_AGE = timedelta(minutes=3)`) or any exception inside the gate after the mode is known → hold with reason `restore_wait_conductor_unknown` / `restore_wait_gate_error`. Before the mode is known, an exception → not held (today's behaviour), logged once.
- The single-slot queue, `recover_stuck_runs`, the 45 s watchdog, the hourly kick, the queue pause, the disk/RAM/benchmark checks and `execute` are unchanged. The gate does no PVE/PBS/restore-host call.
- **Priority of a restore test** (spec order backup > sync > verify > GC; restore tests unspecified → decided here): backup > sync > **restore test** > verify > GC, with one exception against starvation: a GC that is due on an otherwise idle datastore (nothing heavy running or chosen, no prune running) goes first (`restore_wait_gc_due`), mirroring "a due GC outranks a new verify". The planner never aborts a restore test, and never aborts anything for one. Backups always start (also beside a restore test on a slow datastore). Sync rules are unchanged (stage 4's).
- **A restore test occupies its source datastore** (kind `restore`, already in `planner._HEAVY`) while its run is `running` in a reading phase: `READING_PHASES = (None, "setup", "preflight", "helper", "restoring")`. Booting/probing does not read the PBS and occupies nothing.
- **Pure modules stay pure** (`model`, `planner` — `tests/test_conductor_readonly.py` unchanged). No new writer; `restore_gate.py` and `restore_timeline.py` reference no write name. Restore modules are not widened (only `drain()` gets the gate call).
- **Parallel build:** stages 3 and 4 are built at the same time on their own branches from the released stage 2 (`v3.42.0`) and merged 3 → 4 → 5. This plan builds and passes on stage 2 alone and uses no stage-3/4 name. New code goes into NEW modules; shared files get small, delimited additions (list at the end). Report counts kinds generically from `conductor_tasks`, so `backup`/`sync` rows appear once stages 3/4 write them.
- **Migrations: only 38** (39–40 unused), additive, idempotent, mirrored in `db_core.py`.
- **i18n:** keys de + en in their own blocks: `conductor.restore_gate.*`, `light.line_due_restore`, `nis2.conductor_*`, `weekly.conductor_*`. German says **"Dry-Run"**, never "Trockenlauf"/"Probelauf".
- **Report content rules (operator's):** every item listed (no cap, no "+N more"), snapshot dates as date only, no trigger column, no failure details (no `detail` text, no log line, no error), superseded attempts not counted, no ellipsis anywhere; percentages whole and truncated (`nis2_metrics.whole_pct`); this stage draws no chart — if one is added, its y-axis starts at 0.
- Public repo: invented names only (pbs-a, store-a, pve-berlin, example.com). Tests first. No write to production. Versions are not bumped (the release completing 3–5 is v4.0.0; the changelog entry goes under `## [Unreleased]`).
- Box headings in the border (fieldset/legend), no underlined links; any UI change checked at 375 / 1000 / 1920 px.

## Working rules for the implementer

- Own worktree on a branch from tag `v3.42.0` (e.g. `conductor-stage5`). Commit there; never push, tag, merge or bump the version.
- Test env: `. .superpowers/sdd/2026-11-29-backup-conductor-stage2/testenv.sh` then `.venv-test/bin/pytest -q <files>`; before finishing: full suite once + `.venv-test/bin/ruff check app tests scripts && .venv-test/bin/ruff format --check app tests scripts` (never hide the exit code). The user's zsh prints a harmless "chpwd: bad math expression" line.
- No subagents. No call to any real PVE/PBS/restore host. Never read or print tokens or secret files.

## Review Focus

1. **The restore host names the PBS differently** (IP vs FQDN, alias) → the source does not resolve and an active datastore is not gated. Expected: resolution by names, aliases and DNS exactly like the protection column; an unresolved source is logged once with the hint "add the restore host's name as an alias". → Task 2 `test_source_resolves_through_a_connection_alias`, `test_unresolved_source_is_not_held_and_logged_once`.
2. **The conductor tick is failing or stale while a datastore is active** → restore tests from that datastore wait with a visible reason; tests from other datastores run as today. → Task 2 `test_stale_tick_holds_only_active_sources`.
3. **A run that never gets past the disk/RAM check sits at the head of the queue** → GC on its datastore must not starve. → Task 1 `test_a_due_gc_on_an_idle_datastore_goes_before_a_waiting_restore_test`.
4. **A restore run that is booting/probing for a long time** → it no longer occupies the datastore; GC/verify go on. → Task 2 `test_a_probing_run_occupies_nothing`.
5. **A datastore handed back (active → dry run/off) while a run is held** → the next drain pass starts it as today (mode read fresh, not from the last tick). → Task 2 `test_hand_back_releases_a_held_run_at_the_next_pass`.

---

### Task 1: The planner judges queued restore tests (pure)

**Files:**
- Modify: `app/services/conductor/model.py` (two dataclasses, one `State` field at the end of `State`)
- Modify: `app/services/conductor/planner.py` (`plan()` → `_run()`; one call line; new delimited section `# --- restore tests (stage 5) ---` at the end of the file)
- Test: `tests/test_conductor_planner_restore.py` (new; fixtures from `tests/conductor_factories.py`)

**Interfaces — Produces:**
- `model.RestoreWant(run_id: int, group: GroupKey, cluster_id: int | None, queued_at: datetime, scheduled: bool)` — frozen, slots. `group` is the SOURCE `(pbs_host, store, ns, "vm/100" | "ct/100")`.
- `model.RestoreVerdict(run_id: int, group: GroupKey, start: bool, reason: str, mode: str, hold: bool)` — `mode` of the source datastore (`off` when not in `state.datastores`); `hold = not start and mode == "active" and want.scheduled`.
- `State.restore_queue: tuple[RestoreWant, ...] = ()` (queue order).
- Reason constants in `planner`: `RESTORE_START = "restore_start"`, `RESTORE_NOT_CONDUCTED = "restore_not_conducted"`, and the waits `RESTORE_WAITS = ("restore_wait_unknown_datastore", "restore_wait_global_stop", "restore_wait_global_pause", "restore_wait_pbs_maintenance", "restore_wait_gc", "restore_wait_prune", "restore_wait_gc_due", "restore_wait_busy_slow")` — checked in exactly this order, first match wins:
  1. mode `off` → `start=True, reason=RESTORE_NOT_CONDUCTED` (nothing occupied);
  2. datastore not `known` → `unknown_datastore`; 3. `global_stopped` → `global_stop`; 4. global pause live → `global_pause`; 5. `pbs_maintenance` live for the host → `pbs_maintenance`;
  6. a GC running or chosen on the datastore → `gc`; 7. a prune of the same group running or chosen → `prune`;
  8. `_gc_due(ctx, d)` and not `occ.heavy(d.key)` and no prune running → `gc_due`;
  9. `d.slow` and `occ.heavy(d.key)` → `busy_slow`;
  10. else `start=True, reason=RESTORE_START`; the FIRST such verdict of the plan (queue order) occupies the datastore as kind `restore` via `_Occupancy` (counted heavy and in `chosen_on_ds`), so later steps of the same plan see it; later startable ones do not occupy (single slot).
- `planner.restore_verdicts(state: State) -> tuple[RestoreVerdict, ...]` — one per `state.restore_queue` entry, in queue order.
- `planner.restore_verdict(state: State, want: RestoreWant) -> RestoreVerdict` — the verdict of `want`: its entry in `restore_verdicts(state)` when its `run_id` is queued there, else as if appended at the end of the queue.
- `plan(state)` returns exactly what it returned before for a state with an empty `restore_queue`; order inside `_run`: backups, aborts, syncs, **restore tests**, verifies, prunes, GCs, protection. The section emits **no `Action`** (the executor never starts a restore; `engine.active_actions` is untouched).

- [ ] **Step 1: Write the failing tests** (`NOW`, `DS_A`, `ds`, `state`, `task` from the factories; `want(run_id, vmid=100, ds_key=DS_A, ns="", scheduled=True)` a local helper)

```python
def test_without_a_queue_the_plan_is_unchanged(): ...  # same actions as before for 3 existing scenario states
def test_off_datastore_is_not_conducted():
    v = restore_verdicts(state([], datastores=[ds(mode="off")], restore_queue=(want(1),)))
    assert v[0].start and v[0].reason == "restore_not_conducted" and not v[0].hold
def test_waits_while_gc_runs():
    v = restore_verdicts(state([], tasks=[task("gc")], restore_queue=(want(1),)))
    assert (v[0].start, v[0].reason, v[0].hold) == (False, "restore_wait_gc", True)
def test_dry_run_datastore_waits_but_does_not_hold():   # ds(mode="dry_run") + running gc → reason gc, hold False
def test_manual_run_waits_but_is_never_held():          # want(1, scheduled=False) + running gc → hold False
def test_slow_datastore_waits_for_anything_heavy():     # ds(slow=True) + task("verify") → busy_slow; fast ds + verify → start
def test_fast_datastore_starts_beside_backup_sync_verify():  # tasks backup, sync into DS_A, verify → start
def test_prune_of_the_same_group_makes_it_wait():       # task("prune", 100) → restore_wait_prune; prune of vm/101 → start
def test_stop_pause_and_pbs_maintenance_hold_it():      # global_stopped / global_pause_until=NOW+1h / pbs_maintenance={"pbs-a": NOW+1h}
def test_unknown_datastore_waits():                     # ds(known=False) → restore_wait_unknown_datastore
def test_a_due_gc_on_an_idle_datastore_goes_before_a_waiting_restore_test():
    st = state([], datastores=[ds(last_gc_end=NOW - timedelta(days=8))], restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_wait_gc_due"
    assert [a.kind for a in plan(st)] == ["start_gc"]
def test_a_due_gc_on_a_busy_fast_datastore_does_not_hold_the_restore_test():
    # GC due, a backup runs (heavy) → GC cannot start anyway; the restore test starts beside the backup
    st = state([], datastores=[ds(last_gc_end=NOW - timedelta(days=8))], tasks=[backup_task(101)], restore_queue=(want(1),))
    assert restore_verdicts(st)[0].reason == "restore_start" and kinds(plan(st), "start_gc") == []
def test_only_the_first_startable_one_occupies():       # two wants on slow DS_A → first start, second busy_slow
def test_a_chosen_restore_test_keeps_a_slow_verify_back():  # slow ds, open snapshots, want(1) → no start_verify in plan(st)
def test_restore_verdict_of_a_run_not_in_the_queue_is_judged_last():
    st = state([], datastores=[ds(slow=True)], restore_queue=(want(1),))
    assert restore_verdict(st, want(2, vmid=101)).reason == "restore_wait_busy_slow"
    assert restore_verdict(st, want(1)).reason == "restore_start"
def test_the_planner_never_aborts_a_restore():          # running task("restore", 100) + backup due on slow ds → no abort action
```

- [ ] **Step 2:** Run `pytest -q tests/test_conductor_planner_restore.py` → FAIL (`restore_verdicts` not defined).
- [ ] **Step 3:** Implement the model fields and the planner section with the signatures above. `_run(state) -> _Ctx` builds the context and runs the steps; `_Ctx` gets `restore: list[RestoreVerdict]` (default empty); `plan()` and `restore_verdicts()` both call `_run`. `_plan_restore_tests(ctx)` lives in the new section; the only line in `plan`/`_run`'s step list is its call after `_plan_syncs`. The module docstring gets one paragraph on restore tests (priority, the GC-due exception, no abort).
- [ ] **Step 4:** `pytest -q tests/test_conductor_planner*.py tests/test_conductor_scenarios.py tests/test_conductor_readonly.py` → PASS (existing tests unchanged).
- [ ] **Step 5:** Commit `feat(conductor): the planner judges queued restore tests (restore test after syncs, before verifies; a due GC on an idle datastore first)`.

### Task 2: The gate in the restore queue, and the observer sees restore runs

**Files:**
- Create: `app/services/conductor/restore_gate.py`
- Create: `app/db_conductor_restore.py` (queries only; imported directly, not via `app/db.py`)
- Modify: `app/services/restore_orchestrator.py` (`drain()`: the gate call after the benchmark check, before `execute`)
- Modify: `app/services/conductor/observer.py` (`_observe`: two delimited additions)
- Test: `tests/test_conductor_restore_gate.py` (DB-gated), `tests/test_restore_drain_gate.py` (DB-gated; reuses `_DrainServer` and the setup of `tests/test_restore_loop.py::DrainSkipTest`, `restore_worker.execute` always patched)

**Interfaces:**
- Consumes: Task 1 (`RestoreWant`, `restore_verdict`); `engine.last()`, `engine.real_state()`; `backup_location.match_pbs_connection`; `job_view.pbs_host`; `db.list_conductor_datastores()`, `db.conductor_active()`, `db.conductor_dry_run_active()`, `db.list_pbs_connections()`, `db.insert_conductor_decisions()`; `dryrun.decision_row` is NOT used (rows are built here).
- Produces (`app/db_conductor_restore.py`):
  - `running_restore_sources() -> list[dict]`: runs with `status='running'`: `id, vm_id, vmid, guest_type, cluster_id, source_pbs, source_datastore, source_namespace, started_at, phase`.
  - `queued_restore_runs() -> list[dict]`: `id, vm_id, vmid, guest_type, cluster_id, trigger, queued_at` in the order of `db_restore.list_queued_runs()` (same ORDER BY).
  - `latest_gate_row(run_id: int) -> dict | None`: the newest `conductor_decisions` row with `upid = 'restore-run:<id>'`.
- Produces (`restore_gate.py`):
  - `GATE_MAX_AGE = timedelta(minutes=3)`; `READING_PHASES = (None, "setup", "preflight", "helper", "restoring")`; `UPID_PREFIX = "restore-run:"`; `KIND = "restore_test"`, `KIND_MANUAL = "restore_test_manual"`; `RENEW = timedelta(hours=24)`; gate-only reasons `"restore_wait_conductor_unknown"`, `"restore_wait_gate_error"`.
  - `GateAnswer(hold: bool, reason: str, mode: str, group: GroupKey | None)` frozen dataclass.
  - `source_key(source: Mapping[str, Any], vmid: int, guest_type: str, conns: Iterable[Mapping]) -> GroupKey | None` — `("pbs_host", datastore, namespace or "", "ct/<vmid>" if guest_type == "lxc" else "vm/<vmid>")`; None when `source["pbs"]` matches no connection (logged once per host string).
  - `check(run: Mapping[str, Any], plan: RunPlan, *, now: datetime | None = None) -> GateAnswer` — the rule of the Global Constraints, in this order: switches-off shortcut → resolve source → fresh mode → (mode off/unresolved: not held, nothing recorded) → `engine.last()` freshness → `want` → `restore_verdict(engine.real_state(obs.state), want)` → **last-plan check**: when the verdict says start but the last real plan (`engine.last()[1]`) contains `start_gc` on that datastore → `restore_wait_gc`; on a slow datastore any `start_*` with `ds` or `src` equal to it → `restore_wait_busy_slow` → `record(...)` → remember `want` → answer. Never raises.
  - `record(run_id: int, want: RestoreWant, verdict_reason: str, mode: str, now: datetime) -> None` — one `conductor_decisions` row (`kind` = `KIND` or `KIND_MANUAL` for a manual run, `mode` = `"dry_run"` | `"active"`, `reason`, `upid = f"restore-run:{run_id}"`, `cluster_id`, `pbs_host/store/ns/grp` of the source, `virtual_start = virtual_end = now`, `ended=True`) only when the reason differs from `latest_gate_row(run_id)`'s or that row is older than `RENEW`.
  - `waiting_wants() -> tuple[RestoreWant, ...]` — the remembered wants of runs that are still queued, in queue order (one query). In memory: empty after a restart until the next drain pass (the last-plan check covers that gap).
  - `running_tasks(observed: Iterable[Task], conns: list[Mapping]) -> list[Task]` — per running run in a reading phase whose source resolves: `Task(kind="restore", ds=(host, store), ns, group, node="", src=None, started=started_at, ours=False, upid="restore-run:<id>")`, unless an observed `restore` task with the same ds + ns + group exists (live fact F2).
  - `queue_note(run_id: int) -> dict | None` — the last answer for a queued run (`{"reason", "mode", "store"}`) for the restore page (Task 3).
- Observer (`_observe`): right after `tasks = _merge_backups(...)`: `tasks += restore_gate.running_tasks(tasks, connections)` (inside its own try; a failure is logged once and adds nothing); in the `State(...)` call: `restore_queue=restore_gate.waiting_wants()`.
- `drain()`: after the benchmark `continue`, before `execute`:

```python
            if restore_gate.check(run, plan).hold:
                continue  # the conductor holds it (source datastore active and busy); asked again next pass
```

- [ ] **Step 1: Write the failing tests.** `test_conductor_restore_gate.py` sets `engine._set_last((obs, plan_actions))` with a hand-built `Observation`/`State` (factories) and a datastore row in mode `active` via `db.set_conductor_datastore`:

```python
def test_nothing_switched_on_is_never_held():           # no conductor rows → GateAnswer(hold=False, reason="", mode="off"); no row written; engine.last() not read (patched to raise)
def test_active_and_gc_running_holds_and_records_once():  # two checks → hold True both, reason restore_wait_gc, ONE conductor_decisions row kind restore_test mode active
def test_dry_run_records_would_wait_and_does_not_hold():  # mode dry_run → hold False, row mode dry_run reason restore_wait_gc
def test_manual_run_is_recorded_but_not_held():         # trigger manual → hold False, row kind restore_test_manual
def test_stale_tick_holds_only_active_sources():        # last state.now = now-4min: active → restore_wait_conductor_unknown; dry_run → not held
def test_last_plan_with_a_gc_start_holds():             # state shows nothing running, last plan has Action("start_gc", DS_A) → restore_wait_gc
def test_source_resolves_through_a_connection_alias():  # connection api_url https://pbs-a.example.com:8007, alias "10.60.0.5"; source pbs "10.60.0.5" → group ("pbs-a.example.com", ...)
def test_unresolved_source_is_not_held_and_logged_once():  # two checks → hold False, one log line containing "alias"
def test_an_exception_after_the_mode_is_known_holds():  # restore_verdict patched to raise → hold True, reason restore_wait_gate_error
def test_a_reason_change_writes_a_new_row_and_24h_renews(): ...
def test_running_tasks_only_while_reading():            # phases restoring → 1 task kind restore ours False; probing/booting/network → none
def test_running_task_not_doubled_by_the_pbs_reader():  # observed Task("restore", same ds/ns/group) → []
def test_a_probing_run_occupies_nothing():              # running run in phase "probing" + GC due + idle → plan(state) starts GC
def test_waiting_wants_follow_the_queue_and_forget_started_runs(): ...
```

`test_restore_drain_gate.py` (`restore_worker.execute` patched with a fake that records the run id and `record_run_result(..., "passed")`):

```python
def test_held_run_stays_queued_and_the_next_one_from_another_datastore_runs(): ...
def test_without_any_conductor_switch_drain_is_unchanged():  # same result as DrainSkipTest.test_too_big_run_is_skipped_small_one_runs
def test_the_gate_is_asked_last():                      # a run too big for the disk is skipped WITHOUT a gate call (gate patched to fail the test)
def test_hand_back_releases_a_held_run_at_the_next_pass():  # active+GC → held; set mode dry_run; drain again → executed
def test_gate_never_adds_a_start():                     # gate patched to hold=False for everything: exactly the runs the old checks allow run
```

- [ ] **Step 2:** Run `pytest -q tests/test_conductor_restore_gate.py tests/test_restore_drain_gate.py` → FAIL.
- [ ] **Step 3:** Implement. Logging: one INFO line per run when its held reason changes (`restore run <id> held by the conductor: <reason>`), nothing per pass. `restore_gate` imports `engine` lazily inside `check` (engine imports observer, observer imports restore_gate).
- [ ] **Step 4:** `pytest -q tests/test_conductor_restore_gate.py tests/test_restore_drain_gate.py tests/test_restore_loop.py tests/test_restore_queue_watchdog.py tests/test_conductor_observer.py tests/test_conductor_engine.py tests/test_conductor_readonly.py` → PASS.
- [ ] **Step 5:** Commit `feat(conductor): restore tests from an active datastore start only when the planner allows it; a running restore test occupies its datastore`.

**→ Coherent state: gating is live and visible in the logs and the decisions table rows; UI rendering follows.**

### Task 3: Shown — timeline lane, decisions list, light, restore page

**Files:**
- Create: `app/services/conductor/restore_timeline.py`
- Modify: `app/services/conductor/timeline_view.py` (`load()`: one line `data["restore"] = restore_timeline.load(...)`; `build()`: one delimited block appending the lane and the table rows)
- Modify: `app/services/conductor/light.py` (keyword `restore` and two line kinds), `app/services/conductor/page.py` (`lights()`: compute the verdicts once and pass them; `_light_line`: kind `wait_restore`)
- Modify: `app/web/routes_restore.py` + `templates/restore.html` (queued row: one muted line from `restore_gate.queue_note`)
- Modify: `app/i18n/de.json`, `app/i18n/en.json` (block `conductor.restore_gate.*` + `light.line_due_restore`)
- Test: `tests/test_conductor_restore_timeline.py` (new), `tests/test_conductor_light.py` (two tests appended), `tests/test_restore_page_gate.py` (new, route test)

**Interfaces:**
- Consumes: Tasks 1–2 (`RestoreVerdict`, `restore_verdicts`, gate rows `kind in (restore_test, restore_test_manual)`, `queue_note`).
- Produces:
  - `restore_timeline.load(cluster_id: int, since: datetime, until: datetime, now: datetime, names: Mapping[str, str]) -> dict` with `"ran"` (bar sources: `kind="restore"`, `group`, `guest`, `start=started_at`, `end=finished_at` (None while running), `ok` = True for passed/limited, False for failed/error, None otherwise), `"planned"` (bar sources: one per wait span — from a wait row to the run's next gate row, its `started_at`, or `now`; `reason`, `mode`; a `restore_start` row is an instant tick), `"rows"` (decision-table rows in the shape `timeline_view._table` takes: `id, kind="restore", mode ("virtual" for dry_run rows, else "active"), outcome ("held" for an active wait of a scheduled run, "ok" for an active start, "" otherwise), host, store, decided_at, when, what, guest, group, where, reason, note, state, tip`). Only runs of this cluster's guests and gate rows with this `cluster_id`. Empty lists when nothing is in the window.
  - Texts: decision reason = `t("conductor.restore_gate.waits", reason=t("conductor.restore_gate.wait.<reason-suffix>", store=…, pbs=…))` → e.g. de "Restore-Test wartet: GC läuft auf store-a"; state = `conductor.restore_gate.state_dry_wait` ("Dry-Run: würde warten"), `state_dry_start` ("Dry-Run: würde starten"), `state_held` ("Zurückgehalten"), `state_released` ("Freigegeben"), `state_manual` ("Manuell gestartet trotz: {reason}"). Lane label `conductor.restore_gate.lane` ("Restore-Tests"), row captions `row_planned` ("geplant / wartet"), `row_ran` ("gelaufen").
  - `timeline_view.build`: when `data.get("restore")` has bars, a lane `{"id": "restore", "kind": "restore", ...}` after the datastore lanes with two rows (planned = virtual styling, ran = real), bars through the existing `_bar`; `restore["rows"]` join the table input. No lane without bars; existing build tests unchanged (`data` without `"restore"`).
  - `light.pbs_light(..., restore: Sequence[RestoreVerdict] = ())`: per verdict on this host with mode in (dry_run, active): start → `LightLine("due_restore", where, now, "due")` (counts as due: yellow when nothing runs); wait → `LightLine("wait_restore", where, now, <reason>)` (no colour effect). `page._light_line` puts `wait_*` lines into the "due" box with the text `conductor.restore_gate.light_wait` ("Restore-Test {what} wartet: {reason}").
  - Restore page: a queued run with a `queue_note` shows under its VM name `t("conductor.restore_gate.queue_note_held" | "queue_note_dry", reason=…)` (muted, no link).

- [ ] **Step 1: Write the failing tests:**

```python
def test_a_held_run_draws_a_wait_span_until_it_starts(): ...  # rows at 18:00 (wait gc) and 19:10 (start); run started 19:11 → planned span 18:00–19:10 + tick, ran bar from 19:11
def test_decision_row_says_why_it_waits():   # de: reason == "Restore-Test wartet: GC läuft auf store-a"; state "Zurückgehalten"; outcome "held"
def test_dry_run_rows_say_dry_run_never_trockenlauf():  # state starts with "Dry-Run"; no "Trocken" in any text (de)
def test_manual_row_says_it_started_anyway(): ...
def test_runs_of_other_clusters_are_not_drawn(): ...
def test_no_restore_lane_without_bars(): ...  # build(data without "restore") → no lane id "restore"
def test_held_rows_are_never_cut_from_the_table():  # 40 ordinary rows + 1 held restore row → held row present
# tests/test_conductor_light.py
def test_a_startable_restore_test_is_due_and_yellow(): ...
def test_a_waiting_restore_test_is_listed_without_colour(): ...  # green stays green, line kind wait_restore
# tests/test_restore_page_gate.py
def test_queued_run_shows_the_conductors_reason(): ...  # GET /restore as viewer; note text present; no new form/button in the row
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. The restore lane reuses the existing `.rt-bar.is-restore` styles (no new colour); only add CSS if the lane needs a label style the datastore lanes lack.
- [ ] **Step 4:** `pytest -q tests/test_conductor_restore_timeline.py tests/test_conductor_timeline_view.py tests/test_conductor_light.py tests/test_conductor_page.py tests/test_restore_page_gate.py tests/test_i18n.py` → PASS; the controller checks the Run box and the light dialog at 375 / 1000 / 1920 px with the dev seed (`docs/dev-local.md`).
- [ ] **Step 5:** Commit `feat(conductor): restore tests in the timeline, the decisions list, the PBS light and the restore queue`.

### Task 4: Conductor activity — data and summary (migration 38)

**Files:**
- Modify: `app/db_core.py`, `app/db_migrations.py` (migration **38**)
- Create: `app/db_conductor_report.py` (imported directly)
- Create: `app/services/conductor_report.py`
- Modify: `app/web/sync.py` (`auto_sync_loop`: one try-block calling `conductor_report.rollup(now)`, next to the others)
- Test: `tests/test_conductor_report.py` (pure), `tests/test_conductor_report_db.py` (DB-gated)

**Interfaces — Produces:**
- Migration 38 "Conductor: decisions per day for the reports": `CREATE TABLE IF NOT EXISTS conductor_decision_days (day DATE NOT NULL, pbs_host TEXT NOT NULL DEFAULT '', store TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', n INTEGER NOT NULL, PRIMARY KEY (day, pbs_host, store, kind, reason))`. (Why: `conductor_decisions` are trimmed after 14 days; held rows must survive into the monthly report.)
- `db_conductor_report.rollup_decision_days(since_day: date, tz: str) -> int` — replaces the rows of every local day ≥ `since_day` by a `GROUP BY` over `conductor_decisions` with `mode = 'active'` (one transaction; idempotent).
- `db_conductor_report.own_tasks_between(start: datetime, end: datetime) -> list[dict]` (`conductor_tasks` started in `[start, end)`: `pbs_host, store, ns, grp, kind, started_at, ended_at, ok, detail, snapshot_time`), `decision_days_between(first: date, last: date) -> list[dict]`, `conductor_audit_between(start, end) -> list[dict]` (`settings_audit_log` rows with `key LIKE 'conductor.%'`: `key, old_value AS target, new_value AS details, created_at`).
- `conductor_report.ROLLUP_DAYS = 12`; `rollup(now: datetime) -> None` (`since_day` = local today − 12).
- `conductor_report.KIND_ORDER = ("backup", "sync", "verify", "gc", "prune", "protect", "unprotect", "restore_test")` — other kinds follow alphabetically (stage 3/4 kinds appear without a code change).
- `conductor_report.outcome(task: Mapping) -> str`: `ok` True → `"ok"`; `ok` False → `"failed"`; ended with `ok` None → `"aborted"` if `detail` starts with `executor.ABORT_PREFIX`, else `"unknown"`; not ended → `"running"` (not counted).
- `conductor_report.summarize(tasks, decision_days, audit, *, names: Mapping[str, str], slugs_by_store: Mapping[DsKey, list[str]], cluster_slugs: Mapping[str, str], tz: str) -> dict | None` (pure; None when nothing at all):
  - `"datastores"`: one entry per `(pbs_host, store)` with any activity, sorted by label: `{"host", "store", "label" ("<PBS display name> · <store>"), "slugs", "rows": [{"kind", "ok", "failed", "aborted", "unknown", "held", "pct"}]}`. **Superseded:** a failed/aborted/unknown task followed later in the period by an `ok` task with the same `(pbs_host, store, ns, grp, kind, snapshot_time)` is not counted at all. `held` = decision-day rows whose reason is in `executor.HELD_REASONS ∪ planner.RESTORE_WAITS ∪ {restore_wait_conductor_unknown, restore_wait_gate_error}`, kind mapped by `dryrun.TASK_KIND` (`restore_test` stays `restore_test`; `restore_test_manual` and `abort` rows are ignored). Row `restore_test`: `ok` = its `restore_start` rows, `held` = its wait rows, the other columns None. `pct = nis2_metrics.whole_pct(ok, ok + failed + aborted + unknown)` (None when 0; never for `restore_test`). Rows with all counts 0 are left out.
  - `"events"`: every audit row of the reported keys, oldest first: `{"date": <local date>, "event", "target", "change", "slugs"}`. Reported keys and `event`: `conductor.switch` → `switch` (change = "<old> → <new>" parsed from `details` "old -> new"), `conductor.activate` → `activate`, `conductor.hand_back` → `hand_back`, `conductor.datastore` / `conductor.cluster` → `datastore_mode` / `cluster_mode` only when `details` contains `mode=<m>` (change = `<m>`), `conductor.pve_retention_off` / `conductor.pve_retention_restore` → `pve_off` / `pve_restore`; any other `conductor.*` key whose last part contains `activate`, `hand_back` or `takeover` → `other_takeover` (stage 3/4 events, merge note). Nothing else from `details` (no failure text). Target: `host/store` with the host replaced by its display name; `slugs` = the datastore's clusters, `[slug]` for a cluster event, None (= every cluster) for global/PBS switches.
- `conductor_report.section(start: datetime, end: datetime, *, now: datetime, tz: str) -> dict | None` — `rollup(now)`, the three queries, display names (`pbs_topology.display_names`), `slugs_by_store` from every cluster's stored diagram (`dryrun.topology_stores`), → `summarize`. `REPORT_HORIZON_DAYS = 85`: None when `start < now − 85 days` (own tasks are kept 90 days; an older month shows no section rather than a wrong one).
- `conductor_report.for_cluster(section: dict | None, slug: str) -> dict | None` — narrowed to that cluster's datastores and events (`slugs` None or containing it); None when empty.

- [ ] **Step 1: Write the failing tests** (pure ones with plain dicts):

```python
def test_counts_per_datastore_and_kind_in_kind_order(): ...   # gc ok, 3 prunes ok, verify failed → rows ordered verify, gc, prune
def test_a_failure_followed_by_success_is_not_counted():
    rows = summarize([t("verify", ok=False, at=1), t("verify", ok=True, at=2)], [], [], **ctx)["datastores"][0]["rows"]
    assert rows == [{"kind": "verify", "ok": 1, "failed": 0, "aborted": 0, "unknown": 0, "held": 0, "pct": 100}]
def test_aborted_and_unknown_are_told_apart(): ...            # detail "aborted on stop" → aborted; ok None ended → unknown
def test_percent_is_whole_and_truncated():                    # 2 ok of 3 → 66
def test_held_counts_come_from_the_day_rollup(): ...          # reason gc_running on start_gc → gc.held == 1
def test_restore_test_row_counts_releases_and_holds(): ...    # restore_start ×2, restore_wait_gc ×1 → ok 2, held 1, pct None
def test_unknown_kinds_appear_after_the_known_ones(): ...     # kind "backup" (stage 3) first, "zz_new" last, label falls back to the kind
def test_every_event_is_listed_with_its_date_only():          # 25 audit rows → 25 events; date has no time of day
def test_no_failure_detail_reaches_the_report():              # details "prune-backups NOT changed: PVE refused (HTTP 500 …)" → no "refused" in any value
def test_nothing_at_all_is_none(): ...
def test_for_cluster_keeps_its_datastores_and_global_events(): ...
# DB
def test_migration_38_is_idempotent(): ...                    # run twice; rows unchanged
def test_rollup_replaces_recent_days_and_keeps_older_ones(): ... # rows for day-20 survive; day-1 recomputed after a new decision
def test_section_is_none_before_the_horizon(): ...
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_conductor_report.py tests/test_conductor_report_db.py tests/test_conductor_db.py` → PASS.
- [ ] **Step 5:** Commit `feat(reports): conductor activity per datastore — own tasks, held decisions, switches and takeovers (migration 38)`.

### Task 5: Conductor activity in the monthly (NIS2) report and the weekly report

**Files:**
- Create: `templates/report_pdf/_conductor_activity.html`
- Modify: `app/services/nis2_report.py` (`build_nis2_report`: key `"conductor"`; `cluster_view`: narrowed), `templates/report_pdf/report.html` (one `{% include %}` after the calendar appendix), `app/web/sync.py` (`weekly_report_email`: one line appending the weekly section), `app/i18n/*.json` (`nis2.conductor_*`, `weekly.conductor_*`)
- Test: `tests/test_nis2_report.py` (appended tests), `tests/test_weekly_report.py` (appended tests)

**Interfaces:**
- Consumes: Task 4 (`section`, `for_cluster`, `summarize`'s dict shape).
- Produces:
  - `build_nis2_report(...)["conductor"] = conductor_report.section(period.start, period.end, now=now, tz=tz)`; `cluster_view` sets `"conductor": conductor_report.for_cluster(report.get("conductor"), slug)`. JSON-serialisable (dates as `date`, handled by `serialize_report_payload`).
  - The appendix (only when `r.conductor`): `<section class="appendix">`, heading `nis2.conductor_title` ("Ablauf: was Sentinel selbst ausgeführt hat" / "Conductor: what Sentinel ran itself"), one intro sentence `nis2.conductor_intro` (counts of the period; a failed attempt that later succeeded is not counted; holds are moments Sentinel waited on purpose), per datastore a table with the columns `kind | ausgeführt | fehlgeschlagen | abgebrochen | Ergebnis unbekannt | zurückgehalten | Erfolg` (empty cell "–", percent "66 %"), then the events table `Datum | Schaltung | Ziel | Änderung`. Kind labels `nis2.conductor_kind_<kind>` (backup, sync, verify, gc, prune, protect, unprotect, restore_test), fallback the raw kind. No `text-overflow`, no truncation filter, cells wrap.
  - Weekly: `conductor_report.weekly_section(now: datetime) -> weekly_report.Section | None` — `Section(key="weekly.conductor_title", tone="info", items=[Item(name=<datastore label>, detail=<"3× Prune · 1× GC · 1 fehlgeschlagen · 2× zurückgehalten">)])` over the last 7 days; `weekly_report_email` appends it to `report.infos` when not None. Same counting rules as Task 4.
  - `REPORT_FORMAT` in `report_archive.py` is **not** raised (archived reports are not rebuilt; the next generated month carries the appendix).

- [ ] **Step 1: Write the failing tests:**

```python
def test_report_has_the_conductor_section_when_sentinel_ran_something(): ...  # one own GC in the month → r["conductor"]["datastores"][0]["rows"][0]["kind"] == "gc"
def test_report_has_no_conductor_section_without_activity(): ...              # r["conductor"] is None; rendered HTML has no nis2.conductor_title text
def test_rendered_appendix_lists_every_row_without_ellipsis():                # 30 events → 30 <tr> in the events table; no "…" and no "..." in the appendix HTML
def test_rendered_appendix_has_no_time_of_day_and_no_detail(): ...             # no "HH:MM" pattern in the events rows; no own-task detail string
def test_cluster_view_narrows_the_section(): ...
def test_weekly_report_lists_sentinels_own_work(): ...                        # text(report) contains the datastore label and "1× GC"
def test_weekly_report_without_activity_has_no_conductor_section(): ...
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_nis2_report.py tests/test_weekly_report.py tests/test_reporting.py tests/test_i18n.py` → PASS; render one interim PDF with the dev seed and check that no cell is cut.
- [ ] **Step 5:** Commit `feat(reports): the monthly and weekly reports list what Sentinel ran itself`.

### Task 6: Docs, changelog, full check

**Files:**
- Modify: `docs/admin-docs-de.md`, `docs/admin-docs-en.md` (section *Automatisierte Restore-Tests* / *Automated restore testing*: a subsection "Restore-Tests und der Ablauf" / "Restore tests and the conductor"), `docs/user-docs-de.md`, `docs/user-docs-en.md` (*Restore-Tests*, *Berichte*), `docs/adr/0006-sentinel-may-conduct-production.md` (status line: restore tests gated, nothing new written), `README.md` (one sentence in the conductor paragraph), `CHANGELOG.md` (`## [Unreleased]`, `### Added`)
- Test: full suite

- [ ] **Step 1:** Docs state exactly: the gating rule of the Global Constraints (scheduled runs only, source datastore active, dry run only records, manual runs are never held); the reasons a test waits (each wait reason in words); that a restore test counts as a heavy task on its datastore while it reads (until the restore has finished copying) and GC, a slow-datastore verify and a prune of the same group wait for it; the priority (restore test after backups and syncs, before verify; a due GC on an idle datastore first); that the queue, its pause, its self-heal and the watchdog are unchanged; the new report appendix and weekly lines with the counting rules; the live fact F1 as an admin hint ("the restore host's PBS name must match a registered PBS or one of its aliases, else its tests are not gated"). German "Dry-Run".
- [ ] **Step 2:** Changelog entry (no version): restore tests in the planner (gating rule in one sentence, no new start, no manual start), timeline/light/restore-page reasons, report appendix + weekly lines, migration 38.
- [ ] **Step 3:** Full suite + `ruff check app tests scripts && ruff format --check app tests scripts` → PASS; `git diff v3.42.0 --stat` lists only the files of this plan; grep the diff for real site names/IPs (none).
- [ ] **Step 4:** Commit `docs: restore tests in the conductor and conductor activity in the reports`.

---

## Shared files touched (merge notes; merge order 3 → 4 → 5)

| File | Addition (delimited) | Merge note |
|---|---|---|
| `app/services/conductor/model.py` | `RestoreWant`, `RestoreVerdict` after `Action`; `State.restore_queue` as the LAST `State` field | 3/4 may add `State` fields: keep all, order irrelevant (all have defaults). |
| `app/services/conductor/planner.py` | `plan()` body → `_run()`; one call line `_plan_restore_tests(ctx)` after `_plan_syncs(ctx)`; section `# --- restore tests (stage 5) ---` at EOF; one docstring paragraph | 3/4 change `_plan_backups`/`_plan_syncs`: keep theirs, re-insert the one call line after `_plan_syncs`. Rerun `tests/test_conductor_planner_restore.py` after the merge. |
| `app/services/conductor/observer.py` | in `_observe`: `tasks += restore_gate.running_tasks(...)` after `_merge_backups`; `restore_queue=restore_gate.waiting_wants()` in `State(...)` | Two lines; place after whatever 3/4 add to `tasks`. |
| `app/services/conductor/light.py` | keyword `restore=()`; `due_restore` / `wait_restore` lines | — |
| `app/services/conductor/page.py` | `lights()`: verdicts once per request; `_light_line`: `wait_*` | — |
| `app/services/conductor/timeline_view.py` | `load()`: one line; `build()`: one block (restore lane + rows) | 3 adds node/backup bars: keep both. |
| `app/services/restore_orchestrator.py` | `drain()`: 2 lines before `execute` | Not touched by 3/4. |
| `app/web/sync.py` | `auto_sync_loop`: one try-block (rollup); `weekly_report_email`: one line | 3/4 edit `conductor_tick`: no overlap. |
| `app/services/nis2_report.py`, `templates/report_pdf/report.html` | key `conductor`, `cluster_view` line; one include | — |
| `app/web/routes_restore.py`, `templates/restore.html` | queued row note | — |
| `app/db_core.py`, `app/db_migrations.py` | migration **38** only | 3/4 use their own numbers (32–37); keep all entries sorted by number. |
| `app/i18n/de.json`, `en.json` | blocks `conductor.restore_gate.*`, `light.line_due_restore`, `nis2.conductor_*`, `weekly.conductor_*` appended at the end | EOF conflicts: concatenate the blocks; `tests/test_i18n.py` checks parity. |
| `CHANGELOG.md` | `## [Unreleased]` → `### Added` items | Concatenate with 3/4's Unreleased items; the release of 3–5 is v4.0.0. |
| `docs/*`, `README.md`, ADR-0006 | own subsections | Concatenate. |
| **After merging 3 and 4:** `conductor_report` event mapping | add stage-3/4 audit keys (cluster takeover/hand-back, node maintenance, emergency backup/sync) to the explicit labels if the generic `other_takeover` match reads poorly; add their kinds' labels if they record kinds other than `backup`/`sync`. | |

Not touched: `engine.py`, `dryrun.py`, `executor.py`, `pbs_write.py`, `pve_write.py`, `restore_worker.py`, `restore_server.py`, `tests/test_conductor_readonly.py`.

## Not in this plan

Rebuilding archived monthly reports with the new appendix (`REPORT_FORMAT` stays); classifying a pull's `reader` task on the source PBS as `sync` (live fact F3, stage 4); any start, abort or reorder of restore runs by the conductor.
