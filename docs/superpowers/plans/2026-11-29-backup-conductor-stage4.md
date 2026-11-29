# Backup conductor, stage 4 ("Offsite") — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With a route switched to *active*, Sentinel itself pulls each guest's backup group onto the offsite PBS — inside the route's windows, collision-free, restart-safe — after taking over the route's existing PBS sync jobs, with an emergency sync job as dead-man's switch, real runs in the timeline, and protected source snapshots fetched where a pull can still reach them.

**Architecture:** The planner already plans pulls (stage 1). Stage 4 gives each route its own switch (off → dry run → active), lets the engine hand `start_sync` and own-sync aborts of active routes to a new executor part (`sync_exec.py`), and makes every pull a run of a **Sentinel-owned sync job without schedule** (one per route slot) whose group filter, namespaces and owner are set right before the run. All PBS writes stay in `pbs_write.py`; takeover/hand-back, the route checklist and the emergency sync job live in new modules, shared files get small delimited hooks.

**Tech Stack:** Python 3.14, FastAPI, Jinja, plain JS, Postgres (psycopg), pytest; PBS 4.1+ REST API on the pulling PBS.

**Spec:** `docs/superpowers/specs/2026-11-28-backup-conductor-design.md` (sections *Offsite sync*, *Protected snapshots*, *Emergency jobs*, *Resources and limits*, *Priorities*, *Opt-in, dry run and takeover*, *Rights*, *Stages* item 4). Model for style and rules: `docs/superpowers/plans/2026-11-29-backup-conductor-stage2.md` incl. its amendments A1–A9. Facts: `docs/conductor-pbs-api.md`, `.superpowers/sdd/2026-11-29-backup-conductor-stage2/live-facts.md`. Open facts: `.superpowers/sdd/2026-11-29-backup-conductor-stage4/live-facts-needed.md` (cited below as **LF n**).

## Decisions this plan takes (operator: please confirm or overrule before Task 3)

- **D1 — the pull primitive: an own sync job per route slot, run on demand; not `POST /pull`.** Source (`api2/pull.rs`, `server/pull.rs`): a one-off `POST /pull` makes the *caller* the owner of the groups it writes, and `pull_ns` compares owners **exactly** (`params.owner != owner` → "owner check failed"). The existing offsite groups belong to the old jobs' owners (`root@pam`, `backup@pbs` seen live), so every one-off pull of an existing group would fail unless Sentinel changed group owners (a write on data ownership that hand-back would have to undo). Also a one-off pull is worker type `sync` with the target **store** as its only id — neither namespace nor group can be read back, so a crash before the UPID is stored leaves an unattributable pull. A job run is `syncjob` with `remote:remote-store:store:ns:job-id`; the job carries `owner` (allowed with `Datastore.Modify`, which the conductor's `DatastoreAdmin` gives), and the existing "offsite läuft" display already follows running `syncjob` tasks. The job has no schedule, so whatever state a crash leaves it in, it never fires by itself. Cost: two writes per pull (PUT then run), one job per slot (a job cannot run twice at once).
- **D1a — ownership is kept, never changed (live fact K1: offsite groups owned by `root@pam`, Sentinel's token is `backup-sentinel@pbs!<slug>-collector`).** `POST /pull` has no `owner` parameter (source), so it cannot keep the owner. The own job is set, before every run, to exactly the owner the group has (read fresh); a group not yet offsite gets the taken-over job's `owner` (absent = `root@pam`). Setting an owner other than the caller needs `Datastore.Modify` on the offsite datastore (source `check_sync_job_modify_access`; run schema text), which `DatastoreAdmin` gives. `pbs_write` has no call that changes a group's owner (`change-owner` is never sent; a test scans for it). Where a pull would still fail the owner check (no `Datastore.Modify`, so only token-owned groups could be pulled; owner unreadable), the route checklist and the takeover preview show ✗ (`route_owner`).
- **D2 — which switch makes pulls real: the route's own switch.** The spec puts routes under the cluster switch, but a route (source datastore/namespace → offsite datastore/namespace) carries guests of every cluster that backs up into its source, and the PBS sync job taken over is per route, so the takeover unit must be the route. Rules: a route's pull is real only while the **route** is `active`; the guest's **cluster** still holds it by pause/stop and the global switches hold everything (spec *Pause, stop*); a cluster switched `off` contributes no guests, which the route checklist lists before activation. A route left `off` keeps following its cluster's dry run in the dry-run timeline (stage-1 behaviour). This needs nothing from stage 3. Emergency sync jobs belong to the route switch.
- **D3 — pulling PBS ≥ 4.1** for real pulls (LF 1): only from 4.0.11 on is `verified-only` applied before `transfer-last`; that answers the spec's "left to the builder" question: `transfer-last=1` + `verified-only` + `encrypted-only` yields the newest verified encrypted snapshot.
- **D4 — hand-back never aborts a running own pull** (anti-goal "needlessly aborting a sync"); window end and stop do (spec table).
- **D5 — protected source snapshot without a copy: fetched only while a pull can reach it.** A pull skips every snapshot older than the group's newest local snapshot (`last_sync_time > dir.time`, all versions read), so an older protected snapshot can never be fetched once a newer copy exists offsite; a newer one is fetched out of cadence when it is the newest pullable snapshot (`CATCH_UP_MAX = 1`: no extra snapshots, they would take offsite keep slots). Everything else stays reported (stage 2's row and notification).
- **D6 — the emergency sync job fires once** (date form `YYYY-MM-DD HH:MM`, pushed weekly), like the emergency prune (A5); stated in the docs.
- **D7 — a takeover that would copy less than today's job** (groups no guest on the route covers, a guest of a cluster switched off, a job without `encrypted-only`/`transfer-last`) is refused unless the admin ticks one explicit per-route confirmation (audited), like A3.

## Global Constraints

- **Stage 4 writes to a PBS only for a route whose own switch is `active`**, and only: create/prepare/run/delete Sentinel's own sync jobs (`bs-pull-…`, `bs-esync-…`), remove and restore the `schedule` of a taken-over sync job, abort an own pull (window end, stop). No write to PVE. No backup and no restore is started.
- **One write module.** Only `app/services/conductor/pbs_write.py` sends; `tests/test_conductor_readonly.py` lists exactly the new users `sync_exec.py`, `route_takeover.py`, `emergency_sync.py` in `PBS_WRITE_USERS`, and the new pure modules `offsite_ids.py`, `catch_up.py` in `PURE`. Every new writer function validates and refuses (`ValueError`, nothing sent) before sending, reads the config first and sends its `digest`, logs one INFO line, never retries; an `APIError` without `.status` = outcome unknown (observe, do not repeat).
- **`remove-vanished` is never sent as true; Sentinel never deletes a foreign job, group or snapshot.** A taken-over sync job only loses and regains its `schedule` (sync jobs have no `disable`, live fact). Own jobs are recognised by id prefix AND a comment starting with `MARK`.
- **Never two pulls of one group**, never a pull beside a running sync into a namespace covering the group; at most `pulls_per_direction` pulls into and out of each PBS; slow ends as the spec; restart-safe (own task rows, settle by UPID, slot rows written before the run).
- **Mode and switches are re-read from the database right before each write** (route mode, global stop/pause, PBS maintenance of both ends, and `sync_exec.cluster_held` — a stub returning False until stage 3's per-cluster switch is merged).
- **Offsite cadence = the route's weekly cycle**, whatever the guest's backup cadence (also stage 3's "every N hours"): one pull per guest per cycle, copying the newest pullable snapshot at pull time.
- **Parallel build:** stages 3 and 5 are built at the same time from released stage 2 and merged 3 → 4 → 5. Do not import or rely on any stage-3 code. Stage-4 logic goes into new modules and test files; shared files get small additions inside comment-delimited blocks (`# --- stage 4: offsite ---`), all listed in *Shared files touched*. Migrations **35 and 36 only** (37 reserved for a fix during the build), additive, idempotent, mirrored in `db_core.py`. Do NOT touch `conductor_takeover`'s kind CHECK (stage 3 changes it): stage 4 has its own tables.
- **i18n:** new keys only under the prefixes `conductor_offsite.` (UI, checklist, takeover), `conductor.reason.offsite_` (reasons), `notify.conductor_offsite_` / `notifications.type_conductor_offsite_` (notifications), in `de.json` and `en.json`; German says "Dry-Run".
- Admin-only writes, every new write route in `tests/test_auth_roles.py`, every switch change in the audit log old → new. Box headings in the border (fieldset/legend), no underlined links, layouts checked at 375 / 1000 / 1920 px. Percentages whole and truncated; chart axes from 0.
- **Versions:** stage 4 is released as **v3.44.0**, never called v4 (v4.0 = full conduct). The plan bumps no version.
- Public repo: invented names only (`pbs-berlin` source, `pbs-frankfurt` offsite, stores `nas-a` / `nas-off`, remote `berlin`, namespaces `site-a`) in code, tests, docs, changelog.
- **Tests first.** The builder never switches production to active, never writes to production, never starts a restore. Facts not seen live are marked **(LF n)** with the default built meanwhile.
- Test env (own worktree; `.superpowers/` is git-ignored, so not in it): an own Postgres container on port **5435** (`docker run -d --name bs-test-db-s4 -e POSTGRES_USER=backup_reports -e POSTGRES_PASSWORD=backup_reports -e POSTGRES_DB=backup_reports -p 5435:5432 postgres:16`), `BSENTINEL_DATABASE_URL=postgresql://backup_reports:backup_reports@127.0.0.1:5435/backup_reports`, `BSENTINEL_DB_TESTS=1`, `BSENTINEL_SECRET_KEY` from `/Users/wolf/Documents/git/backup-sentinel/.superpowers/sdd/2026-11-29-backup-conductor-stage2/testenv.sh` (never print it). Before each commit: the task's tests; at the end of each task also the full suite and `ruff check app tests scripts && ruff format --check app tests scripts` (ruff 0.14.0, exit code never hidden). Implementers commit on their branch; never push, tag or release.

## Review Focus

1. **Sentinel's own pull ended but the stored task history (hourly) does not show it yet** → no second pull of that group in the same cycle. → Task 3 `test_an_own_pull_that_just_ended_counts_for_the_cycle`.
2. **Crash between `POST /admin/sync/{id}/run` and storing the UPID** → the next tick maps the running `syncjob` to its group through the slot row, starts no second pull of it and does not abort it. → Task 4 `test_crash_between_run_and_record_starts_no_second_pull_and_does_not_abort`.
3. **The old sync job (or a human's "Run now", or the emergency job after Sentinel's return) runs into the namespace** while Sentinel wants to pull a group there → held, never beside it. → Task 3 `test_a_running_job_into_the_namespace_holds_the_groups_pull`, Task 4 `test_the_fresh_read_sees_a_sync_into_the_namespace`.
4. **An offsite group owned by another auth-id than Sentinel's token** (`root@pam`, `backup@pbs`) → the pull job runs as exactly that owner; a new group gets the route owner, never something the emergency job could not write into. → Task 4 `test_the_pull_runs_as_the_groups_owner_and_a_new_group_gets_the_route_owner`.
5. **Hand-back after a human edited, re-scheduled or deleted a remembered sync job** → restore what is still as remembered, report the rest, never fail half-way silently; own pulls keep running. → Task 6 `test_hand_back_reports_a_changed_job_and_keeps_own_pulls_running`.

---

### Task 1: Facts, the fake pulling PBS and the writer for pulls

**Files:**
- Create: `app/services/conductor/offsite_ids.py` (pure), `tests/test_conductor_pbs_write_pull.py`, `tests/test_fake_pbs_pull.py`
- Modify: `app/services/conductor/pbs_write.py` (block at the end + `_JOB_KINDS` + `set_job_disabled` sync branch + `_send` data type), `app/services/pbs.py` (read helpers), `tests/fake_pbs.py`, `tests/test_conductor_readonly.py` (`PURE` += `offsite_ids.py`), `docs/conductor-pbs-api.md` (new section "Stage 4: pulls")

**Interfaces — Produces:**
- `offsite_ids.PULL_JOB_PREFIX = "bs-pull-"`, `EMERGENCY_SYNC_PREFIX = "bs-esync-"`, `MAX_SLOTS = 4`; `route_key(route: Mapping) -> str` (first 16 hex of sha256 of `src_host|src_store|src_ns|dst_host|dst_store|dst_ns`); `pull_job_id(route: Mapping, slot: int) -> str` (`bs-pull-<key>-<slot>`, ≤ 32 chars); `emergency_sync_job_id(route: Mapping, generation: int = 0) -> str`; `is_own_pull_job(job_id: str) -> bool`.
- `pbs_write` (all take `conn`; refuse with `ValueError` before sending):
  - `create_pull_job(conn, job_id, *, store, remote, remote_store, owner, comment) -> None` — `POST /config/sync`, no `schedule`, `max-depth=0`, `transfer-last=1`, `verified-only=1`, `encrypted-only=1`, `remove-vanished=0`, comment with `MARK`; id must start with `bs-pull-`.
  - `prepare_pull(conn, job_id, *, ns, remote_ns, group, owner, rate_in) -> None` — reads the own job (id + `MARK`, refuses one that has a `schedule`), one PUT with `group-filter=group:<group>`, `owner`, `ns`/`remote-ns` when not root, `rate-in` when set, `transfer-last=1`, `max-depth=0`, digest; then one PUT `delete=<key>` (fresh read, its digest) for each of `ns`, `remote-ns`, `rate-in` the job has but must not have.
  - `run_pull(conn, job_id) -> str | None` — own job only; `POST /admin/sync/{id}/run`; the UPID, or None when PBS answers without one (**LF 7/13**: the schema says `null`).
  - `abort_own_pull(conn, upid, *, auth_id) -> None` — only worker type `syncjob` and only a UPID whose auth-id is `auth_id` (`_upid_type`, `upid_auth_id`).
  - `create_emergency_sync_job(conn, job_id, *, store, ns, remote, remote_store, remote_ns, max_depth: int | None, owner, filters: Sequence[str], rate_in: str, schedule: str, comment: str) -> None` — `transfer-last=1`, `encrypted-only=1`, `verified-only=0`, `remove-vanished=0`; each filter as its own repeated `group-filter` key (body as a list of pairs; `parse.urlencode` takes it).
  - `set_own_sync_filters(conn, job_id, filters: Sequence[str]) -> None` (own job only; empty → `delete=group-filter`).
  - `_JOB_KINDS = ("prune", "verify", "sync")`: `set_job_disabled(conn, "sync", …)` behaves like verify (`delete=schedule` / `schedule=<remembered>`), `set_job_schedule` and `delete_own_job` accept `"sync"`.
  - Validation: a filter is `(exclude:)?group:(vm|ct|host)/<name>`; an owner `user@realm` or `user@realm!token` (`[^\s:!@]+@[^\s:!]+(![A-Za-z0-9_.-]+)?`); `rate_in` through `validate.rate_in`.
- `pbs.fetch_group_owner(conn, store, ns, group, timeout=MAINTENANCE_TIMEOUT) -> str | None` (None: no such group); `fetch_running_tasks` and `fetch_pbs_task_history` rows gain `"job_id"` (for `syncjob` the last part of the worker id, else `""`).
- `FakePbs.add_remote(name: str, source: FakePbs, *, host: str)`; `GET /config/remote`; `POST /admin/sync/{id}/run` → a running `syncjob` task, worker id `<remote>:<remote-store>:<store>:<ns>:<id>`, UPID auth-id = the caller's; `finish(upid)` performs the pull as the source code does (filters first, then `transfer-last`, nothing older than the newest local snapshot, exact owner check → task ends `Error: owner check failed`, a new group gets the job owner, verification carried, `protected` not); `FakePbs.run_answer: Literal["upid", "null"] = "upid"`; repeated `group-filter` keys kept as a list; abort of a `syncjob` ends it with an error status.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_conductor_pbs_write_pull.py  (two fakes: src = FakePbs("pbs-berlin"), dst = FakePbs("pbs-frankfurt"),
# dst.add_remote("berlin", src, host="pbs-berlin"); both patched; conn = the dst connection dict)
JOB = "bs-pull-0123456789abcdef-0"

def test_a_pull_job_is_created_without_schedule_and_never_removes_vanished(dst, conn):
    pbs_write.create_pull_job(conn, JOB, store="nas-off", remote="berlin", remote_store="nas-a",
                              owner="backup@pbs", comment="pull slot")
    method, path, params = dst.calls[-1]
    assert (method, path) == ("POST", "/config/sync")
    assert "schedule" not in params and params["remove-vanished"] == "0"
    assert (params["transfer-last"], params["verified-only"], params["encrypted-only"], params["max-depth"]) == ("1", "1", "1", "0")
    assert params["comment"].startswith(MARK) and params["owner"] == "backup@pbs"

def test_prepare_sets_one_group_filter_the_owner_and_removes_a_stale_namespace(dst, conn):
    dst.add_job("sync", JOB, store="nas-off", ns="old", remote="berlin", **{"remote-store": "nas-a", "comment": MARK})
    pbs_write.prepare_pull(conn, JOB, ns="", remote_ns="site-a", group="vm/100", owner="root@pam", rate_in="")
    job = dst.jobs["sync"][JOB]
    assert job["group-filter"] == ["group:vm/100"] and job["owner"] == "root@pam"
    assert job["remote-ns"] == "site-a" and "ns" not in job

def test_prepare_refuses_a_foreign_job_and_an_own_job_with_a_schedule(dst, conn):
    dst.add_job("sync", "s-1234abcd-0001", store="nas-off", comment="weekly")
    dst.add_job("sync", JOB, store="nas-off", comment=MARK, schedule="fri 18:00")
    for job_id in ("s-1234abcd-0001", JOB):
        with pytest.raises(ValueError):
            pbs_write.prepare_pull(conn, job_id, ns="", remote_ns="", group="vm/100", owner="root@pam", rate_in="")
    assert not [c for c in dst.calls if c[0] == "PUT"]

def test_run_returns_the_upid_or_none(dst, conn):
    ...  # own job prepared; run_answer "upid" -> "UPID:pbs-frankfurt:…:syncjob:…"; run_answer "null" -> None

def test_abort_own_pull_refuses_other_types_and_other_auth_ids(conn):
    with pytest.raises(ValueError):
        pbs_write.abort_own_pull(conn, VERIFY_UPID, auth_id=TOKEN)
    with pytest.raises(ValueError):
        pbs_write.abort_own_pull(conn, SYNCJOB_UPID_OF_ROOT, auth_id=TOKEN)

def test_the_emergency_job_sends_every_filter_as_its_own_key(dst, conn):
    pbs_write.create_emergency_sync_job(conn, "bs-esync-0123456789abcdef", store="nas-off", ns="", remote="berlin",
        remote_store="nas-a", remote_ns="", max_depth=None, owner="root@pam",
        filters=["exclude:group:vm/102", "exclude:group:ct/7"], rate_in="", schedule="2026-12-04 20:00", comment="x")
    assert dst.jobs["sync"]["bs-esync-0123456789abcdef"]["group-filter"] == ["exclude:group:vm/102", "exclude:group:ct/7"]
    assert dst.jobs["sync"]["bs-esync-0123456789abcdef"]["verified-only"] is False

def test_a_sync_job_is_disabled_by_removing_its_schedule_and_restored_exactly(dst, conn): ...
def test_remove_vanished_cannot_be_sent_by_any_function(): ...  # source scan of the stage-4 block: no "remove-vanished": "1"
def test_no_writer_function_changes_a_groups_owner(): ...       # source scan of pbs_write: no "change-owner"

# tests/test_fake_pbs_pull.py
def test_the_fake_pull_copies_the_newest_verified_encrypted_snapshot_only(): ...
def test_the_fake_pull_skips_what_is_older_than_the_newest_local_copy(): ...
def test_a_pull_into_a_group_of_another_owner_ends_with_owner_check_failed(): ...
def test_the_fake_pull_does_not_carry_protection_and_a_new_group_gets_the_job_owner(): ...
def test_the_task_rows_carry_the_job_id(): ...  # pbs.fetch_running_tasks / fetch_pbs_task_history -> "job_id" == JOB
```

- [ ] **Step 2:** `pytest -q tests/test_conductor_pbs_write_pull.py tests/test_fake_pbs_pull.py` → FAIL (names missing).
- [ ] **Step 3:** Implement the fake first, then `offsite_ids`, the writer block (one `# ----- sync (stage 4) -----` section at the end of `pbs_write.py`), the two `pbs.py` additions. Write the fact-sheet section: the D1 reasoning with file references, run/abort/job privileges from the schema text, the `owner` exactness, `apply_filters`, the version difference (D3), and what is still open (link LF items).
- [ ] **Step 4:** `pytest -q tests/test_conductor_pbs_write*.py tests/test_fake_pbs*.py tests/test_conductor_readonly.py tests/test_pbs.py` → PASS.
- [ ] **Step 5:** Commit `feat(offsite): writer and fake PBS for Sentinel's own pull jobs; PBS pull facts`.

### Task 2: Tables for the route switch, route jobs, pull slots and own pulls (migrations 35–36)

**Files:**
- Modify: `app/db_core.py`, `app/db_migrations.py`, `app/db_conductor.py` (block `# --- stage 4: offsite ---` at the end; `record_own_task`, `upsert_pbs_tasks`, `list_pbs_tasks` get the new columns)
- Test: `tests/test_conductor_offsite_db.py`

**Interfaces — Produces (in `app/db_conductor.py`, re-exported by `app.db`):**
- Migration **35** "Conductor offsite: route switch, route jobs, pull slots": `conductor_route.mode TEXT NOT NULL DEFAULT 'off' CHECK (mode IN ('off','dry_run','active'))`, `dry_run_since TIMESTAMPTZ`, `active_since TIMESTAMPTZ`; table `conductor_route_jobs(id BIGSERIAL PK, route_id BIGINT NOT NULL, pbs_host TEXT NOT NULL, job_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('sync_job','emergency_sync')), original JSONB NOT NULL DEFAULT '{}', taken_at TIMESTAMPTZ NOT NULL, restored_at TIMESTAMPTZ)` + unique index `(pbs_host, job_id) WHERE restored_at IS NULL`; table `conductor_pull_slots(job_id TEXT PRIMARY KEY, route_id BIGINT NOT NULL, pbs_host TEXT NOT NULL, store TEXT NOT NULL, slot INT NOT NULL, ns TEXT NOT NULL DEFAULT '', remote_ns TEXT NOT NULL DEFAULT '', grp TEXT NOT NULL DEFAULT '', owner TEXT NOT NULL DEFAULT '', prepared_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL)`.
- Migration **36** "Conductor offsite: own pulls and job ids in the task history": `conductor_tasks.route_id BIGINT`, `conductor_tasks.job_id TEXT NOT NULL DEFAULT ''`, `pbs_task_history.job_id TEXT NOT NULL DEFAULT ''`.
- `get_conductor_route(route_id: int) -> dict | None`; `set_route_mode(route_id: int, mode: str) -> None` (`dry_run_since` as `set_conductor_datastore` does it; `active_since = now()` when set to active, kept otherwise); `conductor_routes_active() -> bool`.
- `remember_route_job(*, route_id: int, pbs_host: str, kind: str, job_id: str, original: dict, at: datetime) -> int`; `list_route_jobs(route_id: int | None = None, *, kind: str | None = None, open_only: bool = True) -> list[dict]`; `update_route_job(row_id: int, original: dict) -> None`; `mark_route_job_restored(row_id: int, at: datetime) -> None`.
- `upsert_pull_slot(*, job_id: str, route_id: int, pbs_host: str, store: str, slot: int, at: datetime) -> None`; `prepare_pull_slot(job_id: str, *, ns: str, remote_ns: str, grp: str, owner: str, at: datetime) -> None`; `list_pull_slots(route_id: int | None = None) -> list[dict]`; `delete_pull_slot(job_id: str) -> None`.
- `record_own_task(..., route_id: int | None = None, job_id: str = "")`; `list_own_tasks`/`open_own_tasks` return both; `upsert_pbs_tasks` stores `job_id` (also on conflict); `list_pbs_tasks` returns it.

- [ ] **Step 1: Write the failing tests** (DB-gated, style of `tests/test_conductor_db.py`)

```python
def test_route_mode_roundtrip_sets_dry_run_since_and_active_since(): ...
def test_route_mode_rejects_an_unknown_value(): ...           # CHECK -> psycopg error
def test_route_jobs_open_only_hides_restored(): ...
def test_a_second_open_row_for_the_same_job_is_refused(): ...  # unique index
def test_pull_slot_prepare_records_group_and_owner(): ...
def test_own_pull_task_keeps_route_and_job(): ...
def test_task_history_keeps_the_job_id(): ...
def test_migrations_35_and_36_are_idempotent(): ...            # run twice on a schema with rows: unchanged
def test_routes_active_is_false_until_one_route_is_active(): ...
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement (schema in `db_core.py` too, in one delimited block). **Step 4:** `pytest -q tests/test_conductor_offsite_db.py tests/test_conductor_db.py tests/test_db.py` → PASS.
- [ ] **Step 5:** Commit `feat(offsite): route switch, route jobs, pull slots and own pulls (migrations 35, 36)`.

### Task 3: Routes have a switch; the plans see Sentinel's own pulls

**Files:**
- Create: `app/services/conductor/offsite_observe.py`
- Modify: `app/services/conductor/model.py` (`Route.mode`), `planner.py` (`_sync_candidates`, `_plan_syncs`), `engine.py` (`real_state`, `active_actions`, `tick` condition), `dryrun.py` (`_in_dry_run`, route mapping in `record`), `observer.py` (`_route`, `_sync_history`, one hook call)
- Test: `tests/test_conductor_planner_offsite.py`, `tests/test_conductor_offsite_observe.py`, `tests/test_conductor_engine_offsite.py`

**Interfaces:**
- Consumes: Task 2 (`list_pull_slots`, own rows with `route_id`/`job_id`, history rows with `job_id`), Task 1 (`offsite_ids.is_own_pull_job`).
- Produces:
  - `Route.mode: str = "dry_run"` (last field; the observer always sets the stored mode; the default keeps pure tests and the simulator in stage-1 behaviour).
  - Planner: `_pull_may_start(ctx, g: Guest, r: Route) -> bool` replaces `_cluster_may_start` in `_sync_candidates` = `r.mode in ("dry_run","active")`, the guest's cluster present, not `stopped`, no `pause_until` in the future, no global hold (cluster MODE not consulted: D2). `_namespace_pull_running(ctx, key: GroupKey) -> bool`: a running sync task on the offsite datastore with `group == ""` whose `ns` is the group's namespace or above it (a job's depth is unknown: above counts). `_nothing_new(ctx, g) -> bool`: the newest pullable source snapshot (finished, verified, encrypted) already has a copy (same time) on the offsite group → not a candidate. `start_sync` actions carry `src_ns = g.target[2]`. No sync rule reads `g.plan.cadence`.
  - `engine.real_state`: every route whose mode is not `active` → `mode="off"`. `engine.active_actions` additionally passes `start_sync` whose `route_id` names a route with mode `active` in `state`, and an `abort` of a task that is `ours` with kind `sync` (any route). `engine.tick` also runs when `db.conductor_routes_active()`.
  - `dryrun.record`: before the overlay, routes with mode `off` count as `dry_run` (stage-1: a route without its own switch follows its cluster's dry run); `_in_dry_run(start_sync)` = the action's route has mode `dry_run` in that state.
  - `offsite_observe.apply(state: State, own_rows: list[Mapping], slots: list[Mapping], token_ids: frozenset[str], now: datetime) -> State` (called once at the end of `observer._observe`, before `return`): (a) a running sync task with an own UPID gets the own row's `ns`/`group`; (b) a running `sync` task on a slot's datastore and namespace with `group == ""`, not ours, started at or after `prepared_at − 2 min`, whose UPID auth-id is in `token_ids` (Sentinel's tokens) gets the slot's group and stays `ours=False` (occupies, never aborted); (c) `last_sync[group]` = max with the end of the latest successful own pull; (d) `not_before[("sync", group)]` from own failed pulls with `observer.backoff_until`; (e) `sync_est_s[group]` = the duration of the latest successful own pull.
  - `observer._route` sets `mode=r.get("mode") or "off"`; `observer._sync_history` skips rows whose `job_id` is an own pull job (they are counted per group through (c), never for the whole namespace).

- [ ] **Step 1: Write the failing tests** (pure ones with `conductor_factories`; `route(..)` gains `mode="dry_run"`)

```python
def test_an_active_route_pulls_a_guest_of_a_dry_run_cluster_in_the_real_plan():
    s = real_state(state([sguest(100)], clusters=[cluster(mode="dry_run")], routes=(route(mode="active"),), snaps=pullable(...)))
    assert [a.group for a in kinds(plan(s), "start_sync")] == ["vm/100"]

def test_a_dry_run_route_starts_nothing_real_and_is_recorded_as_dry_run(): ...
def test_a_route_left_off_follows_its_clusters_dry_run_in_the_dry_run_plan_only(): ...
def test_cluster_pause_and_stop_hold_its_guests_pulls_on_an_active_route(): ...
def test_many_backups_a_day_still_one_pull_per_cycle_copying_the_newest():
    snaps = {g.target: tuple(vsnap(DAY_START + timedelta(hours=h)) for h in range(0, 24, 4)), g.offsite: (...)}
    s = state([g], routes=(route(mode="active"),), snaps=snaps, last_sync={g.offsite: CYCLE_START + timedelta(hours=1)})
    assert kinds(plan(s), "start_sync") == []
def test_nothing_new_to_copy_is_no_pull(): ...
def test_a_running_job_into_the_namespace_holds_the_groups_pull():
    s = state([sguest(100)], routes=(route(mode="active"),), tasks=[task("sync", ds_key=DS_B, ns="", src=DS_A, ours=False)], ...)
    s = replace(s, pulls_per_direction={"pbs-a": 3, "pbs-b": 3})   # the line is free: only the namespace rule holds it
    assert kinds(plan(s), "start_sync") == []
def test_start_sync_names_the_source_namespace(): ...
def test_active_actions_pass_syncs_of_active_routes_and_own_sync_aborts_only(): ...

# tests/test_conductor_offsite_observe.py
def test_an_own_pull_that_just_ended_counts_for_the_cycle(): ...        # history empty, own row ended ok 2 min ago -> last_sync
def test_a_running_own_pull_names_its_group(): ...
def test_an_unrecorded_run_of_a_slot_job_is_mapped_to_the_slots_group_and_stays_foreign(): ...
def test_failed_own_pulls_back_off_and_a_success_gives_the_estimate(): ...
def test_runs_of_own_pull_jobs_never_count_for_the_whole_namespace(): ...  # observer._sync_history
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement; keep each shared-file change inside a `# --- stage 4: offsite ---` comment pair.
- [ ] **Step 4:** `pytest -q tests/test_conductor_planner*.py tests/test_conductor_offsite_observe.py tests/test_conductor_engine*.py tests/test_conductor_dryrun.py tests/test_conductor_scenarios.py tests/test_conductor_observer.py tests/test_conductor_readonly.py` → PASS (existing sync tests unchanged thanks to the `Route.mode` default).
- [ ] **Step 5:** Commit `feat(offsite): routes get a switch; real and dry-run plans of pulls; Sentinel's own pulls observed`.

### Task 4: The executor runs pulls (`sync_exec.py`)

**Files:**
- Create: `app/services/conductor/sync_exec.py`, `tests/offsite_world.py` (shared DB test world), `tests/test_conductor_sync_exec.py`
- Modify: `app/services/conductor/executor.py` (two hooks + one notification line), `app/services/notifications.py` (`CONDUCTOR_KINDS`: `offsite_pull_failed: 6`, `offsite_overdue: 6`), `app/i18n/de.json`, `en.json`, `tests/test_conductor_readonly.py` (`PBS_WRITE_USERS` += `sync_exec.py`)

**Interfaces:**
- Consumes: Tasks 1–3; `executor._Run` (`row`, `running`, `_conn`, `_held`, `failed`, `by_host`, `by_id`, `own`, `obs`, `now`), `executor.connection_for`, `observer._switches`, `pbs.fetch_group_owner`.
- Produces:
  - `sync_exec.handles(action: Action, run) -> bool` (`start_sync`, or `abort` of an own open task of kind `sync`); `sync_exec.attempt(run, action) -> None`; `sync_exec.on_tick(run) -> None`; `sync_exec.cluster_held(cluster_id: int | None, now: datetime) -> bool` (returns False — the merge hook for stage 3); `sync_exec.overdue_groups(state: State) -> list[GroupKey]` (pure: a guest on an active route whose newest pullable source snapshot is not offsite and whose last successful pull lies before `cycle_start − 7 days`, or never).
  - Reasons `REASONS = ("offsite_route_not_active", "offsite_no_free_slot", "offsite_namespace_pull_running", "offsite_end_busy", "offsite_owner_unreadable", "offsite_slot_scheduled")`; executor's own reasons (`RECHECK_FAILED`, `ALREADY_RUNNING`, `HELD_BY_SWITCH`, `OUTCOME_UNKNOWN`, `PERMISSION_HELD`, `NO_CONNECTION`) are reused.
  - Hooks in `executor.py`: first line inside `_Run.attempt`'s `try`: `if sync_exec.handles(action, self): return sync_exec.attempt(self, action)`; in `act` after the abort on stop, in its own `try`: `sync_exec.on_tick(run)`; in `_settle_one` a failed own `sync` notifies `offsite_pull_failed` (subject = offsite group).
  - **Start** (in this order; any "no" leaves one decision row with its reason and nothing sent): route re-read `active`; connection of the offsite host; permission hold; fresh running tasks of the offsite PBS (`run.running`): a `sync` of the same group or a `sync` with `group == ""` into its namespace or above → `offsite_namespace_pull_running`; slow end with a backup or verify running (fresh read of that end) → `offsite_end_busy`; more starts this tick into/out of a host than `pulls_per_direction` → guard; a free slot `0 … min(pulls_per_direction(dst), MAX_SLOTS) − 1` whose job is neither running (row `job_id`) nor named by an open own sync row → else `offsite_no_free_slot` (missing slot job: `create_pull_job` + `upsert_pull_slot` first; its owner = the route owner); owner = `fetch_group_owner(...)`, None → the **route owner** (`original["owner"]` of the route's `emergency_sync` row, else of its first `sync_job` row, else `root@pam` when the job had none, else the token's id when the route had no job), unreadable → `offsite_owner_unreadable`; switches re-read (route mode, global stop/pause, maintenance of both hosts, `cluster_held`) → `HELD_BY_SWITCH`; `db.prepare_pull_slot(...)` **before** `pbs_write.prepare_pull(...)`; switches re-read again; `run_pull`; UPID → `db.record_own_task(kind="sync", upid, route_id, job_id, src_host/src_store/src_ns, snapshot_time=<newest pullable source snapshot>, pbs_connection_id)` and a decision row with the expected seconds; `None` or no-status `APIError` → own row without UPID, detail `executor.UNKNOWN` (stage 2's adoption takes the `syncjob` of the same token next tick); refusal → `run.failed(action, "sync", …)` (back-off; 403 → permission hold).
  - **Abort** (planner: window end): only an own open `sync` row whose UPID the observation shows running, once (detail `aborted: window_end`), through the connection that started it, `pbs_write.abort_own_pull(..., auth_id=<that token>)`; refused by the writer (another auth-id, **LF 6**) → logged once, the pull runs to its end.
  - **on_tick**: global stop → every own open `sync` aborted once (`executor.STOP_DETAIL`); a cluster `stopped` in `state.clusters` → its guests' own open pulls likewise; `overdue_groups` → `offsite_overdue` (24 h dedup per group); slot jobs of routes not `active`, idle (not running, no open own row) → `pbs_write.delete_own_job(conn, "sync", job_id)` + `db.delete_pull_slot`.

- [ ] **Step 1: Write the failing tests** (`tests/offsite_world.py`: `OffsiteWorld(monkeypatch)` with `src`/`dst` fakes, a registered offsite connection, one route `berlin` (`nas-a` → `nas-off`) in mode active, guests `vm/100`, `vm/101` with pullable snapshots, `.tick(now)` = `engine.tick(now, act=executor.act)`, `.own()`, `.decisions()`)

```python
def test_a_due_guest_is_pulled_through_a_prepared_own_job(w):
    w.tick(NOW)
    (own,) = [r for r in w.own() if r["kind"] == "sync"]
    assert own["grp"] == "vm/100" and own["job_id"].startswith("bs-pull-") and own["upid"]
    job = w.dst.jobs["sync"][own["job_id"]]
    assert job["group-filter"] == ["group:vm/100"] and "schedule" not in job
    assert [c[1] for c in w.dst.calls if c[0] != "GET"][-2:] == ["/config/sync/" + own["job_id"], f"/admin/sync/{own['job_id']}/run"]

def test_the_pull_runs_as_the_groups_owner_and_a_new_group_gets_the_route_owner(w): ...
def test_crash_between_run_and_record_starts_no_second_pull_and_does_not_abort(w):
    w.fail_next_record()            # db.record_own_task raises once
    w.tick(NOW); w.tick(NOW + timedelta(minutes=1))
    assert len([c for c in w.dst.calls if c[1].endswith("/run")]) == 1
    assert not [c for c in w.dst.calls if c[0] == "DELETE"]
def test_the_fresh_read_sees_a_sync_into_the_namespace(w): ...    # dst runs the old job meanwhile -> row offsite_namespace_pull_running
def test_a_run_without_upid_is_adopted_next_tick(w): ...         # w.dst.run_answer = "null"
def test_window_end_aborts_an_own_pull_exactly_once(w): ...
def test_global_stop_aborts_own_pulls_and_pause_does_not(w): ...
def test_a_route_switched_back_between_plan_and_write_gets_nothing(w): ...
def test_a_403_holds_pulls_on_that_route_and_notifies_nothing_twice(w): ...
def test_a_failed_pull_backs_off_and_notifies_once(w): ...
def test_two_slots_pull_two_groups_and_never_one_group_twice(w): ...  # pulls_per_direction 2
def test_idle_slot_jobs_of_a_route_no_longer_active_are_deleted(w): ...
def test_overdue_groups_after_a_missed_cycle(): ...                    # pure
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_conductor_sync_exec.py tests/test_conductor_executor.py tests/test_conductor_engine*.py tests/test_conductor_readonly.py tests/test_i18n.py` → PASS.
- [ ] **Step 5:** Commit `feat(offsite): the executor pulls a guest's group through Sentinel's own sync job`.

**→ Releasable: no route can be `active` yet (only Task 6 sets it).**

### Task 5: Emergency sync job per route (dead-man's switch)

**Files:**
- Create: `app/services/conductor/emergency_sync.py`, `tests/test_conductor_emergency_sync.py`
- Modify: `app/web/sync.py` (`conductor_tick`: one `try` block after the emergency prune push), `app/services/notifications.py` (`offsite_emergency_ran: 7` per detail, `offsite_emergency_stale: 7`), i18n, `tests/test_conductor_readonly.py` (`PBS_WRITE_USERS` += `emergency_sync.py`)

**Interfaces:**
- Consumes: Task 1 (`create_emergency_sync_job`, `set_job_schedule(conn, "sync", …)`, `set_own_sync_filters`, `delete_own_job`), Task 2 (route jobs), `emergency._zone` and `emergency.stopped` (stage 2, reused, not copied).
- Produces:
  - `COMMENT = f"{MARK} emergency sync — do not edit"`; `DELAY = timedelta(hours=2)`; `STALE_AFTER = timedelta(days=2)`.
  - `fire_at(now: datetime, cycle: list, tz: ZoneInfo) -> datetime` — the first *route cycle start + 2 h* that lies at least 2 h after `now` (spec: fires when Sentinel has been silent 2 h by then); `schedule(now, cycle, tz) -> str` = that moment as `YYYY-MM-DD HH:MM` in the PBS's zone (**LF 9, LF 11**).
  - `filters(route: Mapping, guests: Iterable[Guest]) -> list[str]` — `exclude:group:<group>` for every known guest whose source group lies in the route's source namespace (or below) and whose offsite route is not this one (offsite "none" or another route); groups of no known guest stay included, like the old job.
  - `ensure(route_id: int, now: datetime) -> bool` — create `bs-esync-<key>` (a further generation when a foreign job holds the id) with the route's store/ns/remote/remote-ns, the taken-over job's `max-depth` (none: omitted), the route owner, the route's `rate_in`, the filters and the schedule; remember an `emergency_sync` row (`original = {owner, schedule, filters, pushed_at}`) before the write.
  - `push(now: datetime) -> None` — per active route: re-read the job; `set_job_schedule` only when the wanted string differs (one write per week), `set_own_sync_filters` only when the filters differ, `update_route_job(pushed_at=now)`; errors logged once per route, never raised; nothing while `emergency.stopped(now)` (global stop: the emergency jobs take over).
  - `remove(route_id: int) -> bool` (hand-back: delete the own job, close the row).
  - `fired_since(history: Iterable[Mapping], route_jobs: Iterable[Mapping]) -> list[dict]` — runs of an emergency sync job (`job_id` prefix `bs-esync-`) → one `offsite_emergency_ran` notification "emergency sync ran from … to …" per run; its run counts as a pull for the whole namespace (it is not an own pull job: Task 3's skip does not apply).
  - `stale(route_id: int, now: datetime) -> bool` (`pushed_at` older than `STALE_AFTER`) → `offsite_emergency_stale` and a ✗ row in Task 6's checklist.

- [ ] **Step 1: Write the failing tests**

```python
def test_fire_at_is_the_next_cycle_start_plus_two_hours_two_hours_ahead():
    tz = ZoneInfo("Europe/Berlin"); cycle = [4, "18:00"]                         # Friday 18:00
    assert fire_at(datetime(2026, 12, 4, 15, 0, tzinfo=tz), cycle, tz) == datetime(2026, 12, 4, 20, 0, tzinfo=tz)
    assert fire_at(datetime(2026, 12, 4, 18, 30, tzinfo=tz), cycle, tz) == datetime(2026, 12, 11, 20, 0, tzinfo=tz)
def test_filters_exclude_guests_without_offsite_and_of_other_routes_only(): ...
def test_push_writes_once_a_week_and_follows_filter_changes(): ...
def test_push_survives_an_unreachable_pbs_and_skips_on_stop(): ...
def test_ensure_remembers_before_it_creates(): ...
def test_an_emergency_run_is_announced_once_and_counts_for_the_namespace(): ...
def test_remove_deletes_only_the_marked_job(): ...
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_conductor_emergency_sync.py tests/test_conductor_emergency.py tests/test_conductor_readonly.py` → PASS.
- [ ] **Step 5:** Commit `feat(offsite): emergency sync job per route, pushed while Sentinel is alive`.

### Task 6: Route checklist, takeover and hand-back, admin routes

**Files:**
- Create: `app/services/conductor/route_readiness.py`, `app/services/conductor/route_takeover.py`, `app/web/routes_conductor_offsite.py`, `tests/test_conductor_route_readiness.py`, `tests/test_conductor_route_takeover.py`, `tests/test_conductor_offsite_routes.py`
- Modify: `app/main.py` (one `include_router`), `app/services/conductor/validate.py` (`ROUTE_MODES = ("off", "dry_run")`), `app/services/notifications.py` (`offsite_foreign_job: 6`), i18n, `tests/test_auth_roles.py` (rows in a delimited block), `tests/test_conductor_readonly.py` (`PBS_WRITE_USERS` += `route_takeover.py`)

**Interfaces:**
- Consumes: Tasks 1–5; `readiness.Check`, `readiness._missing_rights`, `readiness._release`, `readiness.MIN_DRY_RUN_HOURS`, `executor.connection_for`, the last tick's state (`engine.last()`), `takeover.switching`-style lock (own lock name `bsentinel.route_takeover`) and the wait for the engine's lock (`takeover.LOCK_WAIT`).
- Produces:
  - `route_readiness.MIN_PULL_PBS = (4, 1)` (D3, **LF 1**).
  - `route_readiness.matching_jobs(route: Mapping, jobs: Iterable[Mapping], hosts: Mapping[int, str]) -> tuple[list[dict], list[dict]]` (pure): *exact* = pull jobs on the offsite PBS with the route's store, ns, remote, remote-store and remote-ns; *overlapping* = other pull jobs into the same store whose namespace range meets the route's, and push jobs on the source PBS towards the offsite store. Own jobs (`MARK`) are neither.
  - `route_readiness.uncovered(route: Mapping, jobs: list[dict], source_groups: Iterable[str], guests: Iterable[Guest], copies: Iterable[Copy]) -> list[tuple[str, str]]` (pure): `(group, why)` with `why ∈ {"no_guest", "cluster_off", "offsite_elsewhere", "unencrypted"}` for every group today's exact jobs copy (their group filters applied with PBS's `apply_filters` rule) that Sentinel would not pull; plus `("*", "copies_more")` when an exact job has no `transfer-last` or no `encrypted-only`.
  - `route_readiness.check_route(route_id: int, *, now: datetime | None = None) -> list[Check]` — keys `route_pbs` (reachable, version ≥ `MIN_PULL_PBS`, may list all tasks), `route_rights` (on the offsite PBS, token of `connection_for`: `Datastore.Backup` + `Datastore.Modify` + `Datastore.Audit` on `/datastore/<dst store>[/<ns>]`, `Remote.Read` on `/remote/<remote>/<src store>` — today's missing set per K2; fix: `pbs-bootstrap.sh --conductor <offsite store> --conductor-remote <remote>/<src store>`, **LF 4**), `route_owner` (per existing offsite group of the route its owner, fresh listing; ✗ listing the groups whose pull would fail the owner check: all groups not owned by the token while `Datastore.Modify` is missing, any group whose owner is unreadable; the preview names the owner each pull will run as, e.g. `root@pam`, and the owner a new group will get), `route_remote` (the remote exists, **LF 8**), `route_source` (the source datastore is registered and readable: without its snapshots nothing can be planned), `route_dry_run` (≥ 24 h), `route_jobs` (✗ on any overlapping job; lists the exact ones that will lose their schedule), `route_coverage` (✗ confirmable, `confirm=f"route:{route_id}"`, D7), `route_protection` (info: protection follows the source only while the offsite datastore is `active` — until Task 8), and for an active route the drift guard `route_drift`: an exact job with a schedule again, an own job with a schedule, the emergency job missing / stale / with other filters than wanted (**LF 12**) → ✗ and `offsite_foreign_job` (24 h dedup).
  - `route_takeover.take(route_id: int, by: str, now: datetime, *, confirmed: bool) -> RouteTakeResult` with `RouteTakeResult(ok: bool, refused: list[Check], disabled: list[str], failed: str, busy: bool)`: refuses on any ✗ or ? (a confirmable ✗ only with `confirmed`); else in this order: per exact job `remember_route_job(kind="sync_job", original=<job as read, incl. owner/schedule>)` **then** `set_job_disabled(conn, "sync", id, True, schedule=None)`; `emergency_sync.ensure`; slot 0 (`create_pull_job`, `upsert_pull_slot`); `set_route_mode(route_id, "active")`; audit `conductor.route_activate` old → new with the disabled jobs. A write failing half-way stops, leaves the mode, reports what was already disabled (remembered: hand-back undoes it).
  - `route_takeover.hand_back(route_id: int, by: str, now: datetime) -> RouteHandBackResult` with `RouteHandBackResult(ok: bool, restored: list[str], skipped: list[str], emergency_left: bool, busy: bool)`: mode → `dry_run` first; own running pulls are NOT aborted (D4); per open `sync_job` row: read the job; gone, or schedule present, or anything but the schedule changed → `skipped` (logged WARNING, audited) and marked restored; else `set_job_disabled(conn, "sync", id, False, schedule=<remembered>)`; `emergency_sync.remove`; idle slot jobs deleted (busy ones by Task 4's `on_tick`); audit `conductor.route_hand_back`.
  - Routes (admin; `next` validated by `validate.relative_path`): `POST /conductor/route/{route_id}/mode` (form `mode` ∈ `ROUTE_MODES`; `active` → 400; audit `conductor.route_mode`), `GET /conductor/route/{route_id}/activate-preview` (HTML fragment of the fresh checklist and what will be switched off), `POST /conductor/route/{route_id}/activate` (form `confirm_route`), `POST /conductor/route/{route_id}/hand-back`; busy → 409.

- [ ] **Step 1: Write the failing tests**

```python
def test_matching_jobs_tells_exact_from_overlapping(): ...   # job at a parent ns, push job on the source, own job ignored
def test_uncovered_lists_groups_of_no_guest_of_an_off_cluster_and_unencrypted(): ...
def test_check_route_refuses_below_pbs_4_1_and_without_remote_read(): ...
def test_route_owner_is_a_cross_for_root_owned_groups_without_datastore_modify(): ...  # groups owner root@pam, token lacks Modify
def test_route_owner_names_root_pam_as_the_pulls_owner_when_rights_are_there(): ...
def test_take_refuses_and_writes_nothing_on_a_missing_right(w):
    w.dst.deny("/access/permissions")  # unknown -> "?" -> refused
    result = route_takeover.take(w.route_id, "admin", NOW, confirmed=True)
    assert not result.ok and not [c for c in w.dst.calls if c[0] != "GET"]
def test_take_remembers_each_job_before_removing_its_schedule(w): ...   # row exists when the PUT is seen (hook on fake)
def test_take_needs_the_confirmation_when_it_would_copy_less(w): ...
def test_take_stopping_half_way_can_be_handed_back(w): ...
def test_hand_back_restores_exactly_the_remembered_schedule(w): ...
def test_hand_back_reports_a_changed_job_and_keeps_own_pulls_running(w):
    route_takeover.take(w.route_id, "admin", NOW, confirmed=True); w.tick(NOW)       # one own pull runs
    w.dst.jobs["sync"][OLD_JOB]["schedule"] = "sat 1:00"                             # a human switched it on again
    result = route_takeover.hand_back(w.route_id, "admin", NOW + timedelta(minutes=5))
    assert result.skipped == [OLD_JOB] and w.dst.jobs["sync"][OLD_JOB]["schedule"] == "sat 1:00"
    assert not [c for c in w.dst.calls if c[0] == "DELETE" and "/tasks/" in c[1]]
    assert w.db_route()["mode"] == "dry_run" and not w.dst.jobs["sync"].get(EMERGENCY_JOB)
def test_the_route_form_cannot_set_active(client): ...                 # 400
def test_route_switch_routes_are_admin_only_and_audited(client): ...   # + rows in test_auth_roles
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_conductor_route_*.py tests/test_conductor_offsite_routes.py tests/test_auth_roles.py tests/test_conductor_readonly.py tests/test_i18n.py` → PASS.
- [ ] **Step 5:** Commit `feat(offsite): a route is switched to active through a checked takeover of its sync jobs, and handed back`.

**→ Releasable (activation through the routes; Task 7 adds the buttons and docs).**

### Task 7: UI, "offsite läuft" for own pulls, timeline, rights script, docs

**Files:**
- Create: `app/services/conductor/route_view.py`, `templates/_conductor_route_switch.html`, `templates/_conductor_route_takeover.html`, `tests/test_conductor_route_view.py`, `tests/test_offsite_sync_own_pulls.py`
- Modify: `app/services/conductor/page.py` (one key per route dict: `"switch": route_view.route_switch(r, now)`), `templates/_conductor_datastore.html` (one `{% include %}` inside the route form loop), `app/services/offsite_sync.py` (`_pull_jobs`, `watching`), `app/services/conductor/timeline_view.py` (lanes of active routes, held reasons), `static/style.css` (block at the end), i18n, `scripts/pbs-bootstrap.sh` (`--conductor-remote REMOTE …`), `tests/test_pbs_bootstrap_script.py`, `README.md`, `docs/admin-docs-de.md`, `docs/admin-docs-en.md`, `docs/user-docs-de.md`, `docs/user-docs-en.md`, `docs/adr/0006-sentinel-may-conduct-production.md` (status line), `CHANGELOG.md` (section `## [Unreleased] — offsite (to be released as v3.44.0)`)

**Interfaces:**
- Consumes: Tasks 2–6. The confirm box reuses stage 2's JS by its data attributes and classes (`data-takeover-open`, `data-takeover-url`, `js-takeover-body`, `js-takeover-form`, `js-takeover-confirm`, `js-takeover-submit`): no change to `static/js/conductor.js`.
- Produces:
  - `route_view.route_switch(route: Mapping, now: datetime) -> dict` — `{mode, since_text, can_set_dry_run, can_take, can_hand_back, preview_url, own_running: int, emergency_text}`; `route_view.take_preview(route_id: int) -> dict` (checklist rows via `readiness.view`-like shape, jobs to switch off, the D7 confirmation text, the emergency job's first fire time).
  - Route box in the datastore dialog: a mode select off / Dry-Run (posts to `/conductor/route/{id}/mode`), *Aktiv schalten …* (dry run ≥ 24 h shown as in stage 2) and *Zurückgeben …*; text label + aria-label next to any colour.
  - `offsite_sync._pull_jobs` adds one job-like dict per row of `db.list_pull_slots()` (prepared `ns`/`remote_ns`, the route's `remote_name`, `remote_store` = route source store, `remote_host` = route source host, `pbs_id` = the offsite connection, `direction="pull"`), replacing a stored row with the same `job_id`; `watching(cluster_id)` is also true while an own pull of a route copying from the cluster's stores is open.
  - `timeline_view`: the offsite datastore lane of an active route draws own pulls solid with the "S" mark and their result; `HELD_REASONS |= set(sync_exec.REASONS)`.
  - `pbs-bootstrap.sh --conductor STORE … [--conductor-remote REMOTE/STORE …] --cluster-slug SLUG [--revoke] [--dry-run]`: `RemoteSyncOperator` on exactly `/remote/REMOTE/STORE` (one line per source store; PBS checks `Remote.Read` on that path) for the user and the token (**LF 4**), validated like the store names, printed and idempotent like the datastore lines; STORE of `--conductor` is the offsite datastore here (`DatastoreAdmin`: `Datastore.Backup` + `Datastore.Modify`, K2).

- [ ] **Step 1: Write the failing tests**

```python
def test_route_switch_offers_take_only_after_24h_dry_run(): ...
def test_route_box_has_text_labels_and_no_active_option_in_the_select(client): ...
def test_offsite_display_shows_an_own_pull_before_the_hourly_job_sync(): ...   # slot prepared vm/100, running syncjob of it
def test_the_offsite_lane_of_an_active_route_shows_own_pulls_solid_with_s(): ...
def test_bootstrap_conductor_remote_dry_run_prints_exactly_the_acl_lines():
    out = run_script("--conductor", "nas-off", "--conductor-remote", "berlin/nas-a", "--cluster-slug", "main", "--dry-run")
    assert "would add: /remote/berlin/nas-a RemoteSyncOperator" in out and "/datastore/nas-off DatastoreAdmin" in out
    assert "/remote/berlin RemoteSyncOperator" not in out.replace("/remote/berlin/nas-a", "")  # never the whole remote
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. Controller checks the datastore dialog (route box, confirm box) and the timeline at 375 / 1000 / 1920 px with the local preview (`./scripts/dev.sh`, preview `backup-sentinel-dev`).
- [ ] **Step 4:** Full suite + ruff → PASS.
- [ ] **Step 5:** Docs (de + en, "Dry-Run" in German): what an active route does and never does (D1–D7 in plain words), the rights (`DatastoreAdmin` could delete snapshots; Sentinel has no call that does; `remove-vanished` never), the checklist, hand-back, the emergency sync job and that it fires once, pulls are aborted at window end and on stop, protected snapshots (what can and cannot be fetched), the experimental mark; README feature line; changelog.
- [ ] **Step 6:** Commit `feat(offsite): route switch in the UI, own pulls in the offsite display and the timeline, rights script, docs`.

### Task 8 (may be cut): Protected source snapshots are fetched while a pull can reach them

**Files:**
- Create: `app/services/conductor/catch_up.py` (pure), `tests/test_conductor_catch_up.py`
- Modify: `app/services/conductor/planner.py` (`_sync_candidates` due rule, `_sync_reason`, `_plan_protection` allowed set), `app/services/conductor/engine.py` (`active_actions`: protect/unprotect on the offsite datastore of an active route), `app/services/conductor/route_readiness.py` (`route_protection` row), `tests/test_conductor_readonly.py` (`PURE` += `catch_up.py`), i18n, docs

**Interfaces:**
- Produces:
  - `catch_up.CATCH_UP_MAX = 1` (D5); `catch_up.wanted(state: State, g: Guest) -> datetime | None` — a finished source snapshot P that is `protected`, verified and encrypted, has no copy (same time) on the offsite group, is newer than the newest finished offsite copy, and is the newest pullable source snapshot; `catch_up.unfetchable(state: State) -> list[tuple[Copy, datetime, str]]` with `why ∈ {"newer_copy_offsite", "newer_snapshot_at_source", "waiting_for_verify"}`.
  - Planner: a candidate is due when `_sync_due(...) or catch_up.wanted(...) is not None` (still only inside an open window, all limits as before); reason `offsite_protected_catch_up` when only the catch-up makes it due.
  - Protection follows the source also on the offsite datastore of an **active route** whose datastore switch is not active: `_plan_protection` allows `protect`/`unprotect` there (same limits, `known`, no PBS maintenance, no global hold), `engine.active_actions` passes them. Unchanged: only protections Sentinel set are ever removed.
  - `route_protection` row: the unfetchable snapshots with their `why` (info), replacing Task 6's interim text.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_protected_newest_snapshot_is_fetched_although_the_cycle_is_done():
    g = sguest(100)
    p = vsnap(DAY_START + timedelta(hours=1)); p = replace(p, protected=True)
    s = state([g], routes=(route(mode="active"),), snaps={g.target: (old, p), g.offsite: (old_copy,)},
              last_sync={g.offsite: CYCLE_START + timedelta(hours=2)})
    (a,) = kinds(plan(s), "start_sync")
    assert a.reason == "offsite_protected_catch_up"
def test_an_older_protected_snapshot_is_reported_never_fetched(): ...
def test_a_protected_snapshot_with_a_newer_verified_one_is_reported(): ...
def test_an_unverified_protected_snapshot_waits_for_its_verify(): ...
def test_the_copy_of_an_active_route_is_protected_although_its_datastore_is_off(): ...
def test_catch_up_never_outside_the_window(): ...
```

- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** `pytest -q tests/test_conductor_catch_up.py tests/test_conductor_planner*.py tests/test_conductor_protection.py tests/test_conductor_engine*.py tests/test_conductor_readonly.py` + full suite + ruff → PASS.
- [ ] **Step 5:** Docs paragraph (de + en); commit `feat(offsite): protected source snapshots are fetched while a pull can still reach them`.

**→ Release `v3.44.0` after the merge 3 → 4 (the merger's job, not the implementer's). Then, with the operator: answer `live-facts-needed.md`, run `pbs-bootstrap.sh --conductor <offsite store> --conductor-remote <remote>` on the pilot's offsite PBS, set the pilot route to Dry-Run for ≥ 24 h, and the operator activates it.**

---

## Shared files touched (merge notes)

Every change sits between `# --- stage 4: offsite ---` / `# --- end stage 4 ---` comments (Jinja: `{# stage 4 #}`), so a 3 → 4 merge is mostly additive.

| File | What stage 4 changes | Merge note |
|---|---|---|
| `app/services/conductor/model.py` | `Route.mode` (last field) | — |
| `app/services/conductor/planner.py` | `_sync_candidates` gate (`_pull_may_start`, `_namespace_pull_running`, `_nothing_new`), `src_ns` on `start_sync`; Task 8: catch-up due rule, reason, `_plan_protection` allowed set | stage 3 edits `_cluster_may_start`/backups: keep both; pulls no longer call `_cluster_may_start` |
| `app/services/conductor/engine.py` | `real_state` (routes), `active_actions` (`start_sync`, own sync abort; Task 8 protect), `tick` condition | stage 3 adds `start_backup` to `active_actions`: keep both branches |
| `app/services/conductor/dryrun.py` | route `off` → `dry_run` in `record`; `_in_dry_run(start_sync)` by route | stage 3 may change `_in_dry_run` for backups: keep the `start_sync` branch separate |
| `app/services/conductor/observer.py` | `_route` mode; `_sync_history` skip of own pull jobs; one `offsite_observe.apply(...)` call before `return` | stage 3 overlays own backups: both are hooks, order irrelevant |
| `app/services/conductor/executor.py` | hook in `_Run.attempt`, hook in `act`, failed-sync notification in `_settle_one` | after merging stage 3: wire `sync_exec.cluster_held` to stage 3's per-cluster pause/stop re-read |
| `app/services/conductor/pbs_write.py` | `_JOB_KINDS` + `"sync"`, sync branch in `set_job_disabled`, `_send` accepts a list of pairs, block at the end | — |
| `app/services/conductor/validate.py` | `ROUTE_MODES` | — |
| `app/services/conductor/page.py`, `timeline_view.py` | one key per route; active route lanes, held reasons | — |
| `app/services/pbs.py` | `fetch_group_owner`; `job_id` in two task readers | — |
| `app/services/offsite_sync.py` | own slots in `_pull_jobs`, `watching` | — |
| `app/services/notifications.py` | `CONDUCTOR_KINDS` + 5 `offsite_*` kinds | stage 3 adds its kinds: union |
| `app/db_core.py`, `app/db_migrations.py`, `app/db_conductor.py` | migrations **35, 36**; stage-4 blocks; `record_own_task(route_id, job_id)`, `upsert_pbs_tasks`/`list_pbs_tasks` `job_id` | stage 3 owns 32–34, stage 5 later numbers; migrations ordered by number; `conductor_takeover` CHECK untouched |
| `app/web/sync.py` | one `try` calling `emergency_sync.push(now)` | stage 3 adds its emergency backup push: separate `try` blocks |
| `app/main.py` | `include_router(conductor_offsite_router)` | — |
| `templates/_conductor_datastore.html`, `static/style.css` | one include; CSS block at the end | — |
| `app/i18n/de.json`, `en.json` | keys `conductor_offsite.*`, `conductor.reason.offsite_*`, `notify.conductor_offsite_*`, `notifications.type_conductor_offsite_*` | JSON merge by key; run `tests/test_i18n.py` after merging |
| `tests/fake_pbs.py` | remote, sync run/finish/abort, repeated `group-filter`, `run_answer` | grows only; stage 3 uses `fake_pve.py` |
| `tests/test_conductor_readonly.py` | `PURE` += `offsite_ids.py`, `catch_up.py`; `PBS_WRITE_USERS` += `sync_exec.py`, `route_takeover.py`, `emergency_sync.py` | union with stage 3's writer list |
| `tests/test_auth_roles.py`, `tests/test_pbs_bootstrap_script.py` | role rows of the four routes; `--conductor-remote` | append-only blocks |
| `scripts/pbs-bootstrap.sh`, `README.md`, `docs/*`, `CHANGELOG.md` | `--conductor-remote`; docs; `[Unreleased] — offsite (v3.44.0)` | the merger orders changelog sections v3.43.0 (stage 3) → v3.44.0 |

## Open facts (build against the default; see `live-facts-needed.md`)

Known: K1 owners (`root@pam` groups, token `backup-sentinel@pbs!<slug>-collector`; settled by D1a), K2 rights missing today (Tasks 6, 7). Open: LF 1 version (Task 6 `MIN_PULL_PBS`), LF 2 sync job shape/owner default (Tasks 4, 6), LF 3 any group of another owner (Task 4), LF 4 `RemoteSyncOperator` privileges (Tasks 6, 7), LF 5 rights after the bootstrap, LF 6 auth-id/status of job runs (Task 4 abort), LF 7/13 answer of the run call (Tasks 1, 4), LF 8 remotes (Task 6), LF 9/11 zone and date-form schedule (Task 5), LF 10 run log (Task 7), LF 12 repeated `group-filter` (Tasks 1, 5, 6).
