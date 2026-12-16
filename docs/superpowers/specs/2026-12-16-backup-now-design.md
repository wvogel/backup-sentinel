# "Backup now": a backup of one guest on request, with a comment and a protection that ends by itself

## Intent

Before an update of a guest the operator wants one fresh backup of exactly that guest, now, without leaving
Backup Sentinel and without starting a vzdump in PVE by hand (which Backup Sentinel reports as a foreign run).
The snapshot is the way back if the update turns out bad days later, so it must still be there then.

## Today

- Backups start only from the plan: `planner._plan_backups` emits `start_backup` for guests that are due
  (night rule, hourly slot); `backup_exec.act` checks each start live and starts the vzdump.
- Outside the cluster's night window nothing starts except an hourly guest's slot (`planner.in_night`,
  `backup_exec.switch_reason` -> `OUTSIDE_NIGHT`).
- Prune keeps one snapshot per day (the last), so a daytime snapshot is usually gone after the next night.
- `protect` / `unprotect` exist as actions, but only for offsite copies ("protection follows the source",
  `planner._plan_protection`, `executor.protection`). A source snapshot protected by a human is mirrored to
  its copy; one without a copy is reported (`planner.protected_without_copy`).
- `backup_exec.result_of`, `observer.NOT_AN_ATTEMPT` and `timeline_view` already know a detail prefix
  `manual` on an own backup (not an attempt, no failure notification). Nothing writes it today.

## Goals

1. A button at a guest that puts one backup of it into the queue.
2. The request goes through the planner and the executor: every rule holds (node busy, datastore slots,
   stop, pause, maintenance of cluster / node / PBS, guest locked, template, moved, target changed, ...).
   The only rule a request "now" skips is the night window.
3. A requested backup goes before every other backup that is due at that moment (operator decision
   2026-12-16). Nothing running is aborted for it.
4. The operator chooses how long the snapshot it made is protected: not at all, or a number of days
   (preselected: 7). Backup Sentinel removes the protection after that time, on the offsite copy too
   (operator decision 2026-12-16).
5. An optional comment, shown at the request and written into the snapshot's notes.
6. The operator sees at the guest what the request is doing: waiting (and why), running, done and protected
   until when, failed, expired.

Non-goals

- Starting backups of guests Backup Sentinel does not back up (cluster not `active`, guest excluded, no
  target).
- A request for many guests at once (operator decision 2026-12-16: not needed).
- Extending a protection later (it can be ended early).
- A notification when a requested backup is done (failure and expiry notify; done is seen at the guest).
- Aborting running work to make room.

Anti-goals

- A second way to start a vzdump beside the planner (a route that posts to PVE itself).
- A protection that never ends, or the removal of a protection a human set.
- A request that silently never runs: every request ends visibly (done, failed, expired, withdrawn).

## Approaches

- **A request row that the planner treats as a due guest** - chosen. One table `conductor_backup_requests`;
  the observer puts the open requests into the `State`, the planner makes the guest a candidate with the
  reason `requested` in front of all others, `backup_exec` starts it like any other and skips only the night
  check. Protection and release are the existing `protect` / `unprotect` actions with a new reason. All
  rules, the decision log, the timeline and the tests of the planner cover it.
- Starting the vzdump from the web route: small and instant, but it bypasses the planner - no queue behind a
  busy node, and every live check would exist twice. Rejected (anti-goal).
- Protecting through vzdump's own `protected` option at the start: one step less and no gap between backup
  and protection, but a new shape of a PVE write that would first have to be proven against a real PVE, and
  its right is the PVE storage user's, not Backup Sentinel's PBS token. Rejected; the PBS write is proven.

## Design

### The request

Table `conductor_backup_requests` (migration; also in `db_core` for a fresh database):

| column | meaning |
|---|---|
| `id` | |
| `cluster_id`, `vmid` | the guest |
| `requested_at`, `requested_by` | who pressed, when |
| `run` | `now` or `night` |
| `comment` | optional, one line, at most 200 characters |
| `protect_days` | 0 = no protection, else 1-365 (form default 7) |
| `not_before` | `night`: start of the night it is meant for; `now`: `requested_at` |
| `expires_at` | `now`: `requested_at` + 24 h; `night`: end of that night window |
| `task_id` | the own backup started for it (`conductor_tasks.id`), latest one |
| `ended_at`, `outcome` | `ok`, `failed`, `expired`, `withdrawn`; NULL = open |
| `detail` | the failure's reason (as the own task's) |
| `pbs_host`, `store`, `ns`, `grp`, `snapshot_time` | the snapshot it made (where and which), set at settle |
| `protect_until` | end of protection: backup end + `protect_days` (NULL with 0) |
| `protected_at` | when Backup Sentinel's protect succeeded (NULL: not yet / never) |
| `notes_at` | when the comment was written into the snapshot's notes |
| `released_at`, `release` | protection over: `expired`, `manual` (the operator released it early), `foreign` (a human removed or had set the flag: nothing of ours to remove), `gone` (snapshot no longer exists), `never` (no protect succeeded before `protect_until`) |

A partial unique index allows one open request per guest. `conductor_tasks` gets `request_id` (provenance of
an own backup: started for this request) and `request_due` (whether the guest was due by the normal rules
when it started). `request_id` decides everywhere (settle, the observer's failure count, the back-off); the
detail prefix `manual` does not survive every path (`STARTING` and `UNKNOWN` replace the detail) and is not
written.

`PROTECT_DAYS_DEFAULT = 7` and `PROTECT_DAYS_MAX = 365` are constants.

### Creating and withdrawing (web)

`POST /clusters/{slug}/conductor/guest/{vmid}/backup-now` (`run=now|night`, `comment`, `protect_days`),
validated in `conductor/validate.py`, admin only, audited
(`conductor.backup_requested`). Refused with a readable reason when: the cluster is not `active`; the guest's
target datastore is not `active` while a protection or a comment is asked for (Backup Sentinel writes
neither there, and a prune job of the PBS could remove the snapshot the next night - the form says so); the
guest is gone, a
template (as last known), excluded from backup or has no target; an open request exists.
Not refused for: stop, pause, maintenance, busy node, a guest that needs attention, a backup of the guest
running right now - the request then waits (it shows why) and runs afterwards.

`POST .../backup-now/{id}/withdraw`: an open request that has no running backup -> `withdrawn`. A backup
already running is not aborted (the page says so; the button is not offered then).

`POST .../backup-now/{id}/release`: protection of a done request ends now (`release = manual`); the unprotect
is carried out by the plan, not the route.

The button opens a small dialog: comment (optional), protection ("kein Schutz" or days, 7 preselected) and,
outside the night window, "jetzt | heute Nacht" (preselected: jetzt) for every guest. Inside the night window
there is no such choice: it is `now`. A `night` request of a guest that is due that night anyway is ONE
backup: the guest's nightly one, first in the queue, carrying the request (comment, protection).

### Observer and model

- `model.BackupRequest(id, cluster_id, vmid, run, not_before, expires_at)` and `State.backup_requests`
  (the open ones without a running own backup).
- `State.request_protect: Mapping[tuple[GroupKey, datetime], RequestProtection]` for done requests whose
  protection is not over: `until`, `own` (protected_at set), `release_now`. A request with `protect_days = 0`
  never appears there.
- `State.request_notes`: done requests with a comment whose notes are not written yet.
- A failed own backup with `request_id`: when the guest was due anyway at its start (`request_due`: night-due
  inside the night window, or slot-due for an hourly guest), it is that night's / slot's attempt like any
  other failure - retry gap, the normal retry (not protected: the request has ended), attention after two.
  Otherwise (a daytime request of a guest that was not due) it is no attempt and changes nothing for the
  night.
- `planner.request_holds(state)` (pure, like `pull_waits`): for every open request the first reason it does
  not start now - `not_yet` (a `night` request before its night), `cluster_stopped`, `cluster_paused`,
  `cluster_maintenance`, `global_stop`, `global_pause`, `node_offline`, `node_maintenance`, `node_busy`,
  `backup_running` (of this guest), `pbs_maintenance`, `datastore_unknown`, `slot_full`; none: it starts
  with this plan. The page shows it ("wartet: ...") and the expiry stores the last one in `detail`. An
  executor hold of the request's action (the decision row) wins over it when newer. These waits are not
  written to the decisions.

### Planner

- `_backup_candidates`: a guest with an open request whose `not_before <= now < expires_at` is a candidate
  whatever its snapshots say, also when it needs attention or is in the back-off after a failure. It still
  needs a target, a cluster that may start (`_cluster_may_start`: mode, stop, pause, maintenance, global
  switch) and no backup of its group running or open. For `run = now` the night check is skipped; for
  `run = night` it applies.
- `_sort_key`: requested guests form the first class, before hourly-due, daily and weekly; among themselves
  the oldest request first. `_fresh_can_start` does not hold a requested guest back.
- The action carries `reason="requested"`. Resources are unchanged (`_can_start`): one vzdump per node, the
  datastore's backup slots (one beside a verify on a slow datastore), node online and not in maintenance,
  PBS not in maintenance.
- Protection (`_plan_protection`, a duty of the TARGET datastore's switch here): for each entry of
  `request_protect` whose snapshot is listed and finished:
  - not `own`, flag `False`, before `until` -> `protect` (`reason="requested"`).
  - `own`, flag `True`, and (`until` passed or `release_now`) -> `unprotect` (`reason="request_over"`).
  - flag unknown (`None`) decides nothing. A flag already `True` before our protect stays a human's.
  Counts against `MAX_PROTECTS_PER_DATASTORE`.
- Prune: a group with a done request whose protect has not happened yet is not pruned (the gap between the
  backup's end and the protect).
- `protected_without_copy` leaves out snapshots in `request_protect`: a pull copies only the newest
  snapshot, so a requested one often has no copy - that is expected, not an alarm.
- The copy of a requested snapshot, where a pull did fetch it, is protected and released by the existing
  rule (protection follows the source) without any change.

### Executor

- `backup_exec._Run.start`, for `reason == "requested"`: the open request is read again from the database
  right before the start (withdrawn, expired or already served -> held, reason `request_gone`); the own task
  is recorded with `request_id` and detail `manual`; `switch_reason` skips `OUTSIDE_NIGHT` for `run = now`
  only. Everything else in `check` is unchanged.
- `settle`: an own backup with `request_id`
  - ended OK (warnings included): the snapshot's time is read from the vzdump log (the archive line,
    `vzdump_log.PBS_ARCHIVE_RE`) and stored on the request with the target group; `outcome = ok`,
    `protect_until = end + protect_days` (none with 0). Log unreadable: asked again on the next ticks; after an hour the request is
    `ok` without a snapshot and shows "not protected: snapshot not identified".
  - failed as an attempt: `outcome = failed` with the reason, notification `backup_request_failed` (with the
    log lines, like `backup_failed`). No automatic retry: the operator is waiting and decides.
  - node was busy / PVE started nothing / aborted on a stop: not an outcome, the request stays open and is
    planned again.
  - lost or unknown: `failed`.
- Expiry: a request still open at `expires_at` with no running backup -> `expired`, same notification kind
  with its own text.
- `executor.protection`: for the two new reasons the live flag is read on the action's own datastore:
  protect only while it shows `false` (a live `true` -> `release = foreign`, nothing recorded as ours);
  unprotect only while it shows `true`. The result is written to the request (`protected_at`,
  `released_at`). The own task row is recorded as today (the observer lays it over the listing).
  A snapshot that no longer exists -> `release = gone`.
- Comment: once the snapshot is listed, the comment is appended to its notes as a line of its own through
  `pbs_write.set_notes` (the live notes are read right before; written once, `notes_at` on the request; the
  rule of `snapshot_notes` that an existing comment is never replaced is kept by appending). The first line
  stays the guest's name: the listing reads the name from it (`vzdump_log.guest_name_from_notes`). On the target
  datastore only; a pull that fetches the snapshot afterwards brings its notes along. The stored listing
  takes the text at once.
- `engine.active_actions`: `start_backup` as today (cluster `active`); the request's `protect`/`unprotect`
  pass with the target datastore `active`, like every write to a datastore.

### What the operator sees

In the guest's expanded row (`_vm_backup_settings.html`, data from `conductor/page.py`), a box in the style
of the others (heading in the border, the button on the border at the right):

```
┌─ Backup ──────────────────────────────────────────────[ ▶ Jetzt sichern ]─┐
│ ⏳ wartet: Node pve3 sichert gerade                                    [✕] │
└────────────────────────────────────────────────────────────────────────────┘

│ ▶ läuft seit 14:02                                                        │
│ ✓ 16.12. 14:02 · vor Update 4.2 · geschützt bis 23.12.    [Schutz aufheben] │
│ ✓ 16.12. 14:02 · geschützt bis 23.12. · nur lokal                           │
│ ✓ 16.12. 14:02 · kein Schutz                                                │
│ ✕ fehlgeschlagen 14:05: <reason>                                           │
│ ⌛ verfallen (24 h nicht gestartet: Cluster pausiert)                        │
```

- The box lists the open request and those of the last 7 days or still protected.
- "nur lokal": the guest has an offsite copy, the group was pulled after the snapshot, and the snapshot is
  not there.
- The waiting reason comes from `planner.request_holds` (above) or, when the executor held the start, from
  its decision row.
- In the guest list the row shows one symbol while a request is open (tooltip: the line above). A running
  requested backup looks like any running backup.
- Non-admins see the lines, not the buttons.
- Timeline, decisions and the Run tab show the start with the reason "auf Wunsch"
  (`conductor.reason.requested`); new hold reason `request_gone`; protection rows "auf Wunsch geschützt" /
  "Schutz nach Ablauf aufgehoben".
- Wording: "Backup Sentinel" in full, guests as "NAME vm/102", German texts terse.

### Edges, decided

- A requested backup in the daytime does not count as the coming night's backup (the backup day starts in
  the evening); inside the night window it does (the guest is not backed up twice that night).
- Pressed while a backup of the guest runs: the request waits and runs afterwards (the running snapshot
  began before the operator pressed).
- The guest's job options (fleecing, mode, notes template, ...) are the nightly ones.
- Target datastore no longer `active` when the backup has ended (switched off after the request): the protect
  waits and the line says "Schutz wartet: Datastore nicht aktiv". A protect that has not succeeded by
  `protect_until` (datastore not active, rights refused) ends as `release = never` ("nicht geschützt"); the
  prune hold ends with it. A snapshot that vanished meanwhile: `release = gone`.
- Datastore switched off / handed back while protections are ours: they stay protected until it is active
  again. The hand-back preview names how many.
- Guest removed from PVE: an open request is withdrawn; a protection still ends on time.
- Emergency jobs, offsite pulls, verify and GC are untouched. A requested backup occupies its node and slot
  like any backup (a verify on a slow datastore leaves one writer).
- Reports (weekly, NIS2) count the snapshot as a normal backup.

## Constraints

- No new shape of a PVE write (the start is `pve_write.start_vzdump` as today). The PBS write is
  `pbs_write.set_protected`, used today on offsite datastores; on the target datastore it needs the same
  right the prune there already needs.
- The planner stays pure; what it needs is in the `State`.
- Provenance is stored (`request_id`, the request's own columns), never derived from times or sizes.
- A cluster or target datastore in dry run or off: no request can be created, nothing is written
  (`test_conductor_dry_run_zero_writes` stays green).
- Public repository: no site data in tests, docs or changelog.

## Left to the builder

- The exact symbols (reuse what the app has for waiting / protected), CSS, and where in the guest list row
  the symbol sits.
- Whether the simulator plans `night` requests into its coming night (it should, if cheap; `now` requests
  are in the real plan only).
- Query shapes, helper names, the notification texts (de/en).
- Tests: planner (priority before hourly/daily/weekly, night skipped only for `now`, every switch still
  holds, expiry, `night`), executor (fresh re-read, `request_gone`, night check), settle (snapshot from the
  log, failure -> outcome + notification, node busy keeps it open), protection (none with 0 days, protect, unprotect after the chosen
  days on the target and on the copy, the comment in the notes, early release, a human's flag untouched, gone), prune hold, `protected_without_copy` exclusion,
  migration and fresh schema, routes (admin only, one open request, refusals), page.
- Docs: user docs de/en, admin docs, README feature list, `docs/conductor-pbs-api.md`, changelog; the wiki
  page after the release.

## Questions for the operator

Answered in the conversation of 2026-12-16 and folded in: priority before all due backups; protection
chosen per request (none or days, default 7), removed by Backup Sentinel on target and copy; optional
comment; no request for several guests at once.

## As built (v4.32.0)

- The comment is a line of its own under the guest's name in the snapshot's notes (the listing reads the name
  from the first line), not "NAME – comment" on one line. Existing notes are never cut.
- Provenance is the `request_id` / `request_due` columns of `conductor_tasks`; no `manual` detail prefix.
- A start PVE refuses (4xx) ends the request as failed; a guest gone from PVE withdraws it silently.
- The prune hold for a protect that is still to be set lasts 24 hours at most.
- A snapshot counts as gone only while other snapshots of its group are listed, or once the time is over.
- A request is never played through in a dry run (cluster not `active`: `cluster_off`).
