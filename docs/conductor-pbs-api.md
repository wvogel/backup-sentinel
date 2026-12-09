# PBS API calls of the conductor (stage 2)

What the conductor's stage 2 asks of a Proxmox Backup Server, and what the PBS
API says about it. Example names only (`pbs-frankfurt`, store `nas-a`).

**Source of every fact: schema, or seen live.** Facts marked **seen live (PBS 4.2)** were read
read-only on real PBS 4.2.10-4.2.12 systems (2026-11-29) and win over the schema wherever the two differ
(list at the end of the table section). The rest is read from the public API viewer data
(`https://pbs.proxmox.com/docs/api-viewer/apidoc.js`, the current PBS 4.x
docs as served on 2026-11-29; the newest changelog entry fetched with it reads
`proxmox-backup 4.2.14-1`) and, where the schema is silent, from the
`proxmox-backup` source (marked *source*). What is still not seen live is listed at the end
("Still not seen live"). `tests/fake_pbs.py` implements exactly this sheet.

Paths below are relative to `/api2/json`. Parameters are form-encoded by
`api_client.api_send`; booleans as `1`/`0`. A privilege is *on an ACL path*;
`/datastore/{store}` also covers namespaces below it as
`/datastore/{store}/{ns}` (propagating).

## Calls

| Call | Parameters | Privilege (ACL path) | Answer |
|---|---|---|---|
| **Start GC** `POST /admin/datastore/{store}/gc` | none | `Datastore.Modify` on `/datastore/{store}` | a UPID string. Task `garbage_collection`, id `{store}`. A second start while one runs fails 400 with the bare text "garbage collection already running" (*source*) |
| **GC status** `GET /admin/datastore/{store}/gc` | none | `Datastore.Audit` on `/datastore/{store}` | `{store, schedule?, next-run?, last-run-endtime?, last-run-state?, duration?, upid?}` plus the counters of the last run (`disk-bytes`, `removed-bytes`, `pending-bytes`, `still-bad`, ...). `upid` = the last run's task |
| **Verify** `POST /admin/datastore/{store}/verify` | `backup-type` (vm/ct/host), `backup-id`, `backup-time` (epoch, >= 1), `ns`, `ignore-verified` (default 1), `outdated-after` (days), `read-threads` (1..32, default 1), `verify-threads` (1..32, default 4), `max-depth` (0..7, default 7) | `Datastore.Verify` on `/datastore/{store}[/{ns}]`, or `Datastore.Backup` plus being the group's owner | a UPID. Scope by the parameters: type+id+time = one snapshot (`verify_snapshot`), type+id = one group (`verify_group`), none = the store or `ns` (`verify`). **The filter applies at every scope, a named snapshot included** (*source*, `verify_filter`): while `ignore-verified` is on (the default) and `outdated-after` is unset, a snapshot with any stored verification state (ok **or failed**) is skipped silently and the task still ends `OK`; with `outdated-after=N` it is verified only when its last verify is older than N days. Only `ignore-verified=0` forces a re-verify, at snapshot level too |
| **Prune one group** `POST /admin/datastore/{store}/prune` | `backup-type`, `backup-id` (both required), `ns`, `keep-last/hourly/daily/weekly/monthly/yearly` (integer **>= 1**), `dry-run`, `use-task` | `Datastore.Modify` on `/datastore/{store}[/{ns}]`, or `Datastore.Prune` plus group ownership | without `use-task`: a **list** `[{backup-type, backup-id, backup-time, keep, protected}]`, the call blocks until done; `ns` is on the rows of a **dry run** in a non-root namespace only, a real synchronous result never carries it (row shape: *source*, the schema leaves the answer shape loose). With `use-task=1`: a UPID. With `dry-run=1`: the same list, nothing deleted, no task |
| **Protect a snapshot** `PUT /admin/datastore/{store}/protected` | `backup-type`, `backup-id`, `backup-time` (epoch, >= 1), `protected` (boolean), all required; `ns` only when not root | `Datastore.Modify` on `/datastore/{store}[/{ns}]`, or `Datastore.Backup` plus group ownership | `null`. An unknown snapshot: 400 `snapshot vm/100/<time> does not exist!` (*source*, `update_protection`). A protected snapshot is never pruned and takes no keep slot |
| **Query protection** `GET /admin/datastore/{store}/protected` | `backup-type`, `backup-id`, `backup-time`, `ns` | `Datastore.Audit` on `/datastore/{store}[/{ns}]`, or `Datastore.Backup` plus ownership | the schema says `null`, the *source* returns the flag as a boolean |
| **Notes of a snapshot** `GET` / `PUT /admin/datastore/{store}/notes` | `backup-type`, `backup-id`, `backup-time`, `ns`; `PUT` also `notes` (text; the snapshot listing shows its first line as `comment`) | `GET`: `Datastore.Audit` on `/datastore/{store}[/{ns}]`, or `Datastore.Backup` plus ownership. `PUT`: `Datastore.Modify`, or `Datastore.Backup` plus ownership | `GET`: the notes as text; `PUT`: `null`. Stored in the manifest's unprotected part, so a pull carries them for a snapshot it copies anew. Backup Sentinel writes them only where they are empty (v4.20.1; the rights are from the schema, not yet seen refused live) |
| **Abort a task** `DELETE /nodes/{node}/tasks/{upid}` | `node` may be `localhost` | own tasks, or `Sys.Modify` on `/system/tasks` | `null`. "Try to stop": the task ends with an error status; poll the status call |
| **Task status** `GET /nodes/{node}/tasks/{upid}/status` | none | own tasks, or `Sys.Audit` on `/system/tasks` | `{upid, node, pid, pstart, starttime, type, id, user, tokenid?, status: "running"\|"stopped", endtime?, exitstatus?}`; `exitstatus` is `'OK'`, `'Error: <msg>'` or `'unknown'` |
| **Task list** `GET /nodes/{node}/tasks` | `running`, `limit` (default 50, 0 = all), `start`, `since`, `until`, `typefilter` (substring), `store`, `userfilter`, `errors`, `statusfilter` | own tasks, other users' only with `Sys.Audit` on `/system/tasks` | `[{upid, node, pid, pstart, starttime, endtime?, status?, user, worker_type, worker_id}]` (the shape `fetch_running_tasks`/`fetch_pbs_task_history` parse) |
| **Task log** `GET /nodes/{node}/tasks/{upid}/log` | `start`, `limit`, `test-status` | as task status | log lines |
| **Prune job config** `GET /config/prune`, `GET /config/prune/{id}` | | `Datastore.Audit` (list); `Datastore.Audit` or `Datastore.Verify` (one) on the job's store | `{id, store, schedule, disable?, ns?, max-depth?, comment?, keep-*}` |
| **Change a prune job** `PUT /config/prune/{id}` | `schedule`, `disable`, `store`, `ns`, `max-depth`, `comment`, `keep-*`, `digest`, `delete` | `Datastore.Modify` on the job's store | `null` |
| **Create a prune job** `POST /config/prune` | `id`, `store`, `schedule` (required), `disable`, `ns`, `max-depth`, `keep-*`, `comment` | `Datastore.Modify` on the store | `null` |
| **Verify job config** `GET /config/verify[/{id}]` | | `Datastore.Audit` or `Datastore.Verify` on the store | `{id, store, schedule?, ignore-verified?, outdated-after?, read-threads?, verify-threads?, ns?, max-depth?, comment?}` |
| **Change a verify job** `PUT /config/verify/{id}` | all of the above, `digest`, `delete` | `Datastore.Verify` on the store | `null` |
| **Datastore config** `GET /config/datastore`, `GET /config/datastore/{name}` | | `Datastore.Audit` on `/datastore/{name}` (the list shows the ones allowed) | `{name, path, gc-schedule?, maintenance-mode?, prune-schedule?, keep-*?, verify-new?, tuning?, comment?, ...}` |
| **Change a datastore** `PUT /config/datastore/{name}` | `gc-schedule`, `maintenance-mode` (`read-only` \| `offline` \| `delete` \| `unmount` \| `s3-refresh`, optional `,message=...`), `prune-schedule`, `verify-new`, `keep-*`, `comment`, `digest`, `delete`, ... | `Datastore.Modify` on `/datastore/{name}` | `null` |
| **Groups / snapshots** `GET /admin/datastore/{store}/groups`, `.../snapshots` | `ns`; snapshots also `backup-type`, `backup-id` | `Datastore.Audit` on `/datastore/{store}[/{ns}]`, or `Datastore.Backup` for owned groups | groups: `{backup-type, backup-id, backup-count, last-backup, files, owner?, comment?}`; snapshots: `{backup-type, backup-id, backup-time, files, owner?, protected?, size?, verification?: {state: "ok"\|"failed", upid}}` |
| **Own privileges** `GET /access/permissions?path=` | `path` | any user | `{path: {Priv: propagate-bit}}`; a privilege that is listed is granted |

Task ids (worker id = the `worker_id` of the task row; **never parse it out of
a UPID**, see "UPID escaping"):
- backup `store:[ns/]type/id[/time]`; GC `store` (*source*).
- **prune (group, synchronous or `use-task`): worker type `prune`,
  `{store}:{ns}:{type}/{id}`**, e.g. `nas-a:berlin:vm/111`, root namespace
  `nas-a::vm/114` (seen live, PBS 4.2).
- **prune job run: worker type `prunejob`, worker id = the STORE only** (no job id,
  no namespace; seen live, PBS 4.2). Which namespaces a run pruned can only be
  taken from the job configuration (store, `ns`, `max-depth`); with more than one
  prune job on the store a run cannot be attributed and marks nothing.
- **verify job run: worker type `verificationjob`, `{store}:{job-id}`** (seen live, PBS 4.2).
- **verify of a group or snapshot in the ROOT namespace: `{store}:vm/100` and
  `{store}:vm/100/69F2C380`** (no empty ns part; the time is hex, upper case, `%08X`; seen live,
  PBS 4.2). In a non-root namespace: `{store}:{ns}/{type}/{id}[/{hex}]` (*source*, not seen live).
  Store-wide verify: `store` (or `store:ns`, *source*).
- `pbs._task_target` reads all of these correctly (a prune job and a verify job run give the store without
  a group; tested against the fake).

**UPID escaping (seen live, PBS 4.2).** In the UPID's worker-id field the
escaping is systemd-style: `-` becomes `\x2d`, `:` becomes `\x3a`, `/` becomes `-`;
letters, digits, `_` and `.` stay. Worker id `nas-off:site-a:vm/111` appears as
`nas\x2doff\x3asite\x2da\x3avm-111`. The UPID's node field is the PBS's node name
(its hostname), also when the task list was asked through `localhost`; the task row's `node` says `localhost`
then. Worker ids are read from the task rows only, never out of a UPID.

## Decisions the later tasks depend on

**(a) Disabling a job without deleting it.**
- *Prune job:* `PUT /config/prune/{id}` with `disable=1`. Restoring: `disable=0`,
  or `delete=disable` when the job had no `disable` key before (exact
  restore). The `schedule` of a prune job is mandatory and **cannot** be
  deleted (not in the deletable list).
- *Verify job:* **there is no `disable` flag** (not in create, update or the
  answer). Disable by `PUT /config/verify/{id}` with `delete=schedule`
  (`schedule` is optional on a verify job and deletable); restore with
  `schedule=<the remembered expression>`. A verify job without a schedule is
  never started by PBS's scheduler. Consequence for the reader:
  `fetch_pbs_job_configs` derives `enabled` only from `disable`, so a verify
  (or sync) job whose schedule was removed still reads `enabled=True` with an
  empty `schedule`; the observer must treat an empty schedule as "off".
- *Sync job:* also no `disable`; `schedule` is deletable (same method).
- `delete` is an **array** parameter. `api_send` url-encodes with no `doseq`,
  so a Python list becomes its repr (`['schedule']`) and PBS refuses it. Pass
  one property as a plain string; several would need repeated keys, which
  `api_send` cannot send: use one call per property. (The fake answers 400 to
  a list, so a test catches this.)
- `digest` (SHA-256 of the config as read) can guard against a concurrent edit.

**(b) A datastore's GC schedule: remove and restore.** The schedule is
`gc-schedule` on the datastore config. Remove: `PUT /config/datastore/{name}`
with `delete=gc-schedule`. Restore: the same call with
`gc-schedule=<remembered expression>`. An absent `gc-schedule` in `GET
/config/datastore` means none (`fetch_pbs_job_configs` already skips those).
Deleting it does not touch a running GC. A datastore may also carry the old
embedded `prune-schedule` and `keep-*`; they are separate from prune jobs.

**(c) The synchronous group prune and the task list (`use-task`).**
Without `use-task` the call blocks and returns the result list, **but it still
opens a task** (`WorkerTask::new("prune", ...)`, *source*): the task exists
while the call runs and stays in the history afterwards, worker type `prune`,
id `{store}:{ns}:{type}/{id}`, finished `OK`. `dry-run=1` returns before any
task is opened, so a dry run leaves no trace. With `use-task=1` the call
returns a UPID at once and the work runs as that task (poll status).
Without any `keep-*` parameter nothing is removed ("keeping all"); `keep-*`
below 1 is refused, so "keep all" is expressed by sending none.

**(d) "First at a given date, then daily" as a calendar event.** One
expression cannot say it: the format is `[WEEKDAY] [[YEARS-]MONTHS-DAYS]
[HH:MM[:SS]]`; there is no open-ended range, no reverse days, no repetition of
ranges, and no timezone (the server's). A date alone (`2026-12-03 02:00`) runs
once. The nearest single expressions and their limits:
- `*-*-03..31 02:00`: daily at 02:00 on days 3 to 31 of **every** month: it
  skips the 1st and 2nd of every month and does not start at a given date.
- `2026-12-03..31 02:00`: daily from 3 December to the end of that month only.
- `2027..2099-*-* 02:00` (a year range; the docs allow ranges in every field,
  untested): daily from 1 January 2027, i.e. a start at year granularity.

Use two steps instead: set `YYYY-MM-DD HH:MM` first and, once that day is
past, replace it with the daily expression (`*-*-* HH:MM`, or `daily` for
00:00). The conductor is level-triggered, so "date reached → daily" is just a
rule evaluated each cycle. PBS checks all schedules once a minute.
Examples from the docs: `sat 03:00`, `mon..fri 02:00`, `*-*-* 02:00`, `Sat *-1..7 15:00`.

**Backup Sentinel's emergency prune job (Task 10, A5)** uses the date form only: `YYYY-MM-DD 03:00`, the first 03:00 at
least 7 days after the last sign of life, pushed forward once a day while Backup Sentinel runs (the string changes once
a day, at 03:00). One job per namespace of an active datastore, `max-depth=0`, id `bs-emg-<24 hex>` (a hash of
store and namespace; a further generation when a foreign job holds the id), comment `backup-sentinel emergency
prune — do not edit`. Its keep is built from the observer's own per-group resolution: per option the most
generous value over every group of the namespace and its default; a namespace where any group gets no retention
for a lasting reason (do not prune, no retention row, a guest without target, conflicting claims) gets NO job,
and readiness lists it ("Kein Notfall-Prune für …"). Accepted limitations: without Backup Sentinel it fires ONCE, 7 days
after the last sign of life, not daily. A calendar event has no timezone: PBS reads it in its own zone, which
Backup Sentinel reads once a day (`GET /nodes/localhost/time` → `timezone`, schema; not seen live yet) and computes the
date in - then the job never fires earlier than 7 days after the last push. When the zone cannot be read, the
app's zone (`BSENTINEL_DEFAULT_TIMEZONE`) is used and the error is at most the offset between the two zones. A
datastore whose hand-back did not complete keeps its emergency job pushed until it does. A job not pushed for 2
days raises `conductor_emergency_stale` and a ✗ row. A run shows as `prunejob` with the store as worker id;
Backup Sentinel attributes it through the job configuration and announces it (`conductor_emergency_ran`).

**(e) Privileges, one line each** (ACL path `/datastore/{store}` unless said):
GC start `Datastore.Modify`; GC status `Datastore.Audit`; verify
`Datastore.Verify` (or `Datastore.Backup` + owner; the namespace path
`/datastore/{store}/{ns}` is checked); group prune `Datastore.Modify` (or
`Datastore.Prune` + owner); abort a task: own task, else `Sys.Modify` on
`/system/tasks`; task status/log/list of others' tasks: `Sys.Audit` on
`/system/tasks`; prune job read `Datastore.Audit`, write `Datastore.Modify`;
verify job read `Datastore.Audit`/`Datastore.Verify`, write `Datastore.Verify`;
datastore config read `Datastore.Audit`, write `Datastore.Modify`; groups and
snapshots `Datastore.Audit`. Backup Sentinel's token is not the owner of the groups
(backups come from PVE), so the owner alternatives do not apply: the token
needs `Datastore.Modify` and `Datastore.Verify` on `/datastore/{store}` (with
propagate). Which built-in role bundles these is not read from the schema.
Delete of a prune job asks `Datastore.Verify` in the schema (probably a doc
slip). Since v4.25.0 Backup Sentinel deletes a foreign prune, verify or pull sync job that PBS never runs by itself
(no schedule, a prune job also: disabled) on a datastore it conducts, and creates a remembered one again at a
hand-back (`pbs_write.delete_off_job`, `recreate_job`); a job that is switched on is never deleted.

**(f) A finished task's exit status:** `GET /nodes/localhost/tasks/{upid}/status`
→ `status: "stopped"` and `exitstatus: "OK"` or `"Error: <msg>"`; while
`status` is `"running"` there is no `exitstatus`. The task list's `status`
field carries the same end status for finished rows (`OK`, `WARNINGS: n`,
errors as text); `fetch_pbs_task_history` already reads it.

**(g) Prune job `max-depth` (schema).** `max-depth` is "how many levels of namespaces should be operated on:
`0` = no recursion, empty = automatic full recursion" (0..7). A prune job with `ns` but without `max-depth`
therefore prunes that namespace AND every namespace below it, and one without `ns` covers the whole store.
Backup Sentinel's own prune job always sends `max-depth` (`create_prune_job(..., max_depth=)` is a required keyword;
the emergency job of a namespace passes 0). Comment: at most 128 characters, no control characters (schema).
The fake's prune-job run (`run_job("prune", id)`, effect when the task finishes OK) follows this: the job's `ns`
plus sub-namespaces down to `max-depth`, the job's own keep values, nothing without a keep, protected kept.

**(h) `digest` (schema + source).** `GET /config/prune/{id}` (and verify, sync, datastore) return the digest at
the TOP level of the answer, next to `data`: `{"data": {...}, "digest": "<64 hex>"}`; it covers the whole
configuration FILE, so any change to any job of that kind changes it. `PUT` (and `DELETE` of a job) take
`digest`; a stale one is refused with HTTP 400 `detected modified configuration - file changed by other user? Try
again.` (*source*, `detect_modified_configuration_file`). Backup Sentinel reads before every config edit and sends the
digest of that read; `DELETE` carries it in the query string. A missing job answers as a plain config
error (HTTP 400 in the fake; the status is not seen live and the code never branches on it).

**(i) Which tasks Backup Sentinel aborts (allow-list).** Only worker types `verify`, `verify_group`, `verify_snapshot`
(source `admin/datastore.rs`: the worker type of a verify started through the API by scope). Refused by
construction: `garbage_collection` (a half-swept chunk store costs days), backup/reader, sync, `prune`,
`prunejob`, `verificationjob` and anything else. The UPID must match the schema pattern as a whole; the worker
id is never read.

## Other facts worth knowing

- **A pulled snapshot does not reliably carry the source's verification (seen live, PBS 4.2).** In one
  offsite group the oldest copy carried `verification{state: ok, upid}` with the UPID of the SOURCE PBS's node, a
  newer copy had been verified by the local verification job (UPID of this PBS's node), and the two newest
  copies had no `verification` object at all. Both shapes exist; `verification` is optional on a snapshot
  row. Provenance by the UPID's node works for the carried case.
- A pull copies the verification state with the manifest, so `verification` on
  a snapshot in a sync target is the source's. Because the verify filter skips
  any snapshot with a stored state (ok or failed) at every scope, a verify on
  a sync target with the default `ignore-verified` (or with `outdated-after`)
  silently verifies nothing there. The only safe call on a sync target is
  `ignore-verified=0`, also for a single named snapshot.
- Validation the fake mirrors (schema): `max-depth` 0..7, `read-threads` and
  `verify-threads` 1..32 (calls and jobs), job id and store 3..32 characters
  matching `^[A-Za-z0-9_][A-Za-z0-9._\-]*$`, `digest` `^[a-f0-9]{64}$`,
  `keep-*` >= 1, schedules must be calendar events (an empty string is refused).
- Maintenance mode `offline` refuses every data call on the store (GC status,
  groups, snapshots too), the configuration stays readable and writable;
  `read-only` refuses writes only.
- "Garbage collection already running" comes back as that bare text from the
  start call (*source*).
- `outdated-after` is in days; `0` is deprecated. A snapshot is verified again only when
  `floor(elapsed days since its last verify) > outdated-after` (PBS; the fake follows it).
- Maintenance modes: a datastore in `read-only`/`offline` refuses write
  operations (*source*: GC and prune look the store up for writing); the fake
  refuses GC and prune then.
- UPID format (schema regex): `UPID:{node}:{pid 8 hex}:{pstart 8-9 hex}:{task_id 8-16 hex}:{starttime 8 hex}:{wtype}:{wid}:{authid}:`; the worker id is escaped
  systemd-style (**seen live**, see "UPID escaping" above). A UPID travels as one percent-encoded path segment
  (`:` and `\` included) in `/nodes/localhost/tasks/{upid}`.
- The fake's guesses (not facts): HTTP 400 for an unknown datastore, the text
  of an aborted/failed task status, UTC buckets in the prune arithmetic.

## Seen live (PBS 4.2.10-4.2.12, 2026-11-29, read-only)

Each of these corrects or confirms the schema-based text above (invented names only; the real outputs stay
out of the repo):
- **seen live (PBS 4.2):** UPID escaping, systemd-style (above).
- **seen live (PBS 4.2):** worker types and ids `prune` (`store:ns:vm/111`, root `store::vm/114`), `prunejob`
  (id = store), `verificationjob` (`store:job-id`), verify of a group or snapshot in the root namespace
  (`store:vm/100/69F2C380`).
- **seen live (PBS 4.2):** calendar strings in real configs include single-digit hours (`0:30`, `8:00`, `sat 1:00`,
  `sun 0:15`); the fake accepts all of them.
- **seen live (PBS 4.2):** snapshot rows may or may not carry `verification`; a carried one may name the
  source's node.
- **seen live (PBS 4.2):** the node name in a UPID is the PBS's hostname.
- **seen live (PBS 4.2):** a prune job without `ns` means the root namespace with full depth: it covers every
  namespace of the store. A prune job without any `keep-*` exists (schedule only): it prunes nothing.
- **seen live (PBS 4.2):** prune job rows carry no `disable` key while it is unset; verify and sync jobs have no
  `disable` at all and always showed a `schedule`. Datastore config rows have no `maintenance-mode` key when
  unset and no embedded `keep-*` / `prune-schedule`.
- **seen live (PBS 4.2):** the GC status answer has `store`, `schedule`, `next-run`, `last-run-endtime`,
  `last-run-state: "OK"`, `duration`, `upid`, the counters and `cache-stats{hits,misses}`; task rows have
  `upid`, `node`, `pid`, `pstart`, `starttime`, `endtime`, `status: "OK"`, `user`, `worker_type`, `worker_id`.
- **seen live (PBS 4.2):** PBS has only built-in roles. `Datastore.Modify` (GC, prune of foreign-owned groups,
  datastore and prune-job config) exists only in `DatastoreAdmin`; `Datastore.Verify` in `DatastoreAdmin` and
  `DatastorePowerUser`. The conductor's token therefore needs `DatastoreAdmin` on `/datastore/<store>` of each
  conducted datastore; this role could also delete snapshots and groups, and Backup Sentinel has no call that does.
  A task is aborted without `Sys.Modify` only by the auth-id that started it: start and abort with the same
  connection.

- **seen live (PBS 4.2):** a sync does NOT carry the `protected` flag: the same snapshot was protected on the
  source and unprotected on the pulling PBS. Protection has to be set on the target by its own call.

**Still not seen live:** a calendar expression that fires "first on a date, then daily"; the status text of a failed and of an aborted task (the fake's text is a guess);
`maintenance-mode` as returned when set; the verify worker id in a non-root namespace.

## Operator checklist (read-only GETs on the pilot PBS; items 1, 3-7 and 9 are done, see above)

1. `GET /version` once: confirm the PBS release (the schema above is the
   current 4.x docs, the pilot may be older: a missing `disable` on a prune
   job or `verify-threads` would show in step 3).
2. `GET /access/permissions?path=/datastore/<pilot store>` with the conductor's
   token: are `Datastore.Modify` and `Datastore.Verify` granted (not only
   `Datastore.Audit`)? `GET /access/permissions?path=/system/tasks`: `Sys.Audit`
   (list) and `Sys.Modify` (abort)?
3. `GET /config/prune`, `GET /config/verify`, `GET /config/sync`: do the real
   answers contain `disable` for prune only? Does a verify job without a
   `schedule` appear without the key (and is one listed at all)?
4. `GET /config/datastore/<store>`: format of `gc-schedule` and
   `maintenance-mode` as returned; are `keep-*`/`prune-schedule` set on the
   store (legacy embedded retention)?
5. `GET /admin/datastore/<store>/gc`: which fields appear (`upid`,
   `last-run-state`, `next-run`) and the text of `last-run-state`.
6. `GET /nodes/localhost/tasks?limit=20&typefilter=prune` after a prune the
   operator ran by hand: worker id of a prune task (root namespace and a
   nested one), the status text of finished/failed/aborted tasks, and whether a
   UPID escapes `/` and `:` as `\x2f`/`\x3a`.
7. `GET /nodes/localhost/tasks/<upid>/status` of one finished and one failed
   task: `exitstatus` text.
8. Calendar events: no read-only way to test a write expression; try
   `2027..2099-*-* 02:00` and `2026-12-03 02:00` only when the operator edits
   a schedule by hand in the GUI (the GUI validates the expression).
9. `GET /admin/datastore/<store>/snapshots?backup-type=vm&backup-id=<id>`: the
   `verification` object of a verified snapshot, including whether a pulled
   snapshot already carries `upid` of the source.

## Stage 4: pulls

What Backup Sentinel sends to the **pulling (offsite) PBS** for a route switched to *active*, and why. Every call
lives in `app/services/conductor/pbs_write.py`, section `sync (stage 4)`.

### The pull primitive: an own sync job per route slot, not `POST /pull`

- `POST /pull` (source `src/api2/pull.rs`) makes the **caller** the owner of the groups it writes and has no
  `owner` parameter. `server/pull.rs` (`pull_ns`) compares owners **exactly**: `params.owner != owner` ends
  the group with `sync group … failed - owner check failed`. Offsite groups belong to the old jobs' owners
  (`root@pam`, `backup@pbs`; owners are **mixed within one namespace**, seen live), so a one-off pull of an
  existing group would fail unless Backup Sentinel changed the group's owner - which it never does
  (`change-owner` is never sent; a test scans the writer for it).
- A one-off pull is worker type `sync` with the target **store** as its only id: neither namespace nor group
  can be read back. A job run is `syncjob` with worker id `remote:remote-store:store:ns:job-id`
  (`server/sync.rs`, `do_sync_job`), so the job id is readable from the task list (`job_id` in
  `fetch_running_tasks` / `fetch_pbs_task_history` rows).
- So every pull is a run of a Backup Sentinel-owned sync job **without schedule** (`bs-pull-<route key>-<slot>`,
  comment starting with `MARK`), one per slot (a job cannot run twice at once: PBS refuses
  `job … is already running`). Right before each run one PUT (with the read's digest) sets
  `group-filter=group:<group>`, `owner` = **the group's current owner** (read per group from
  `GET /admin/datastore/{store}/groups`; a group not yet offsite: the route owner, i.e. the taken-over job's
  `owner`), `ns` / `remote-ns`, `rate-in`, `transfer-last=1`, `max-depth=0`, `remove-vanished=0`, and
  `verified-only` / `encrypted-only` as the taken-over job had them (live: true on every real job). Keys that
  must go are removed one `delete=` PUT at a time, each after a fresh read. Then `POST /admin/sync/{id}/run`.
- Cost: two writes per pull. Whatever state a crash leaves a slot job in, it never fires by itself.

### Privileges (schema text of the run endpoint, `api2/config/sync.rs` `check_sync_job_modify_access`)

- Run: `Datastore.Backup` on the target datastore/namespace, `Remote.Read` on `/remote/<remote>/<remote-store>`
  (exactly that path); **an owner other than the caller needs `Datastore.Modify`** there. `DatastoreAdmin`
  carries Audit, Modify, Read, Verify, Backup, Prune (live); `RemoteSyncOperator` carries Remote.Audit +
  Remote.Read (live). The owner named must itself have `Datastore.Backup` (root@pam has).
- Job config: `Datastore.Audit` + `Datastore.Backup` on the job's ACL path; `remove-vanished=1` would need
  `Datastore.Prune` - never sent.
- Abort (`DELETE /nodes/localhost/tasks/{upid}`): without `Sys.Modify` only the auth-id that started the task.
  A run Backup Sentinel starts carries its token's auth-id (the endpoint passes the caller to `do_sync_job`);
  scheduled runs and GUI runs are `root@pam`'s (live) and are never aborted.

### Filters and the order of filters (D3)

- `apply_filters` (`pbs-api-types`): no include filter = every group; an `exclude:` filter always wins;
  `type:`, `group:`, `regex:`.
- PBS 4.0.11 and 4.1.0 apply `verified-only` / `encrypted-only` **before** `transfer-last`, so
  `transfer-last=1` copies the newest verified + encrypted snapshot. PBS 3.4.0 cut by `transfer-last` first
  (newest unverified → nothing copied). Real pulls therefore need the pulling PBS ≥ 4.1 (live: 4.2).
- Nothing older than the group's newest local snapshot is copied (`last_sync_time > dir.time`); the newest
  local one is re-synced. A copy carries the source's verification, never `protected` (live).

### The emergency sync job (`bs-esync-<route key>`)

Created at takeover, pushed weekly: `schedule` in the date form `YYYY-MM-DD HH:MM` (the PBS's own zone,
`GET /nodes/localhost/time` → `timezone`, which comes **with a trailing newline**), `transfer-last=1`,
`encrypted-only=1`, `verified-only=0`, `remove-vanished=0`, the taken-over job's `max-depth` and filters plus
`exclude:group:<g>` for every known guest whose offsite route is another one. Each filter is sent as its own
repeated `group-filter` form key (the property is an array).

### Seen live (stage 4, 2026-11-29)

`/admin/sync` rows carry `last-run-upid`; a RUNNING job has no `last-run-state` / `last-run-endtime`. Status
texts of `syncjob` runs: `OK`, `sync aborted`, `sync failed with some errors.`, null while running. The log
line `task triggered by schedule '…'` appears only on scheduled runs. Two source stores can feed one offsite
namespace (two jobs, same `store` + `ns`, different `remote-store`).

### Still open (see `.superpowers/sdd/2026-11-29-backup-conductor-stage4/live-facts-needed.md`)

LF 7/13 (the answer of the run call: a UPID is expected; `null` is handled as "outcome unknown", adopted
next tick), LF 11 (a date-form schedule as stored), LF 12 (repeated `group-filter` keys read back as a list).
