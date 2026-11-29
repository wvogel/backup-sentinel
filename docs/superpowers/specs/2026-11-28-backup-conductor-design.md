# Design: the conductor — Sentinel runs backups, sync, prune, GC and verify itself

**Date:** 2026-11-28
**Status:** Approved 2026-11-28
**Working name:** "conductor" (German UI: "Ablauf"). The name is the builder's to
polish; the German operator calls it "Dirigent".

## Intent and why

Today Sentinel only watches. The work itself is done by scheduled jobs on every
Proxmox VE cluster (backup jobs) and every Proxmox Backup Server (sync, prune,
garbage collection, verify). Each of those jobs has its own clock and knows
nothing about the others. The operator's daily pain:

- verify and GC run at the same time on one datastore,
- prune sometimes runs while GC is running,
- several backup jobs per node are needed because guests go to different
  targets, so a node does two passes,
- too many nodes write to one datastore at once and everything crawls,
- one long backup of a large guest leaves the small ones unprotected for hours.

The change: **all scheduled jobs are switched off and Sentinel conducts.** It
starts one task at a time per guest, per node, per datastore, in a sensible
order, knowing what else is running. After a restart it looks at what the
machines are doing and carries on.

**Reader/user:** one operator (IT lead) running several clusters and PBS hosts,
with PBS datastores on dedicated NAS volumes, some on HDD RAID ("slow").
The project is open source; everything site-specific must be a setting.

## Goals

- Every guest has **one backup target** and optionally **one offsite target**.
  New guests are protected automatically by the cluster default.
- Daily (or weekly) backups run **guest by guest**, never as multi-guest jobs,
  shortest expected duration first, respecting per-datastore writer limits.
- Offsite copies are **pull syncs started by Sentinel per guest**, inside time
  windows, one per line direction.
- Prune, GC and verify run in an order and at times that do not collide.
- Sentinel being down must not mean "no backups": **emergency jobs** on PVE/PBS
  take over by themselves and Sentinel keeps pushing them into the future while
  it lives.
- **Restart-safe:** no stored step pointer. Every cycle derives the next action
  from the real state of the machines.
- The operator can **pause, stop, continue**, prepare a PBS or a node for
  maintenance, and start a backup of any guest by hand.
- A **status per PBS and per node** says how bad an idea a restart is right now.
- Navigation with three clearly labelled areas: Backup, Restore, Reports.
- Opt-in per cluster and per datastore; monitoring-only stays the default.

## Non-goals

- Backup targets that are not PBS (NFS/local vzdump targets).
- Bandwidth limits for backups (an optional rate limit exists for sync only).
- Agents on nodes. Everything goes through the PVE and PBS APIs.
- Automatic emergency measures on a full datastore. Sentinel warns and
  *suggests* prune + GC; the operator decides.
- Protecting backups against a compromised Sentinel in code. With prune rights
  Sentinel can delete backups; the real protection is immutable snapshots on the
  offsite storage itself, which is an operations task outside this project.
- Falling back to a different target when the configured one is unreachable
  (it would invalidate the dirty bitmap). Sentinel waits and warns.

## Anti-goals (would make this a failure even if it "works")

- A guest that silently never gets backed up because nobody configured it.
- Sentinel and a leftover scheduled job fighting each other unnoticed.
- A Sentinel restart or crash that leaves the night's work stuck or doubled.
- Aborting a GC (all progress is lost) or needlessly aborting a sync (the
  week's delta is downloaded again over a thin line).
- Real host/guest/site names, internal addresses or production screenshots in
  the repository, tests, docs or changelog.

## Constraints (checked against PVE 9 / PBS 4 API schemas and source, not yet on a live system)

- **One vzdump per node.** vzdump takes a per-node lock; a second one waits.
  Node concurrency is therefore 1 and parallelism comes from several nodes.
- **Dirty bitmap.** It lives in the QEMU process. It is lost on guest
  stop/start. It **survives** live migration and a failed backup. It is
  invalid when the previous snapshot on the target is missing or the target
  changes. No API field exposes its state beforehand; the guest's `uptime`
  resets on migration and is *not* an indicator.
- **vzdump for one guest:** `POST /nodes/{node}/vzdump` with `vmid`, `storage`,
  `mode`, `fleecing` (`enabled=1,storage=<id>`), `remove=0`. `job-id` is
  root-only — do not use. `bwlimit`/`performance` need `Sys.Modify`.
  **Trap:** if the PVE storage has keep limits configured, `remove=0` makes
  vzdump fail once the limit is reached. Storage keep limits must be absent
  (or keep-all).
- **Pull without a job:** `POST /pull` on the pulling PBS with `store`, `ns`,
  `remote`, `remote-store`, `remote-ns`, `group-filter` (`group:vm/100`,
  `exclude:` prefix), `transfer-last`, `verified-only`, `encrypted-only`,
  `rate-in`. Needs `Datastore.Backup` on the target **plus group ownership**,
  and `Remote.Read`. A `remote` entry must exist on the pulling PBS.
- **Aborting a pull** restarts the interrupted snapshot; only chunks already in
  the group's last complete local snapshot are skipped. The delta is fetched
  again.
- **Verify one group:** `POST /admin/datastore/{store}/verify` with
  `backup-type`, `backup-id`, `ns`, `ignore-verified`, `outdated-after`,
  `read-threads`, `verify-threads`. Already-verified chunks are remembered
  within one task (so across all snapshots of that group), not across tasks.
  Aborting keeps the snapshots already verified.
- **A pull copies the verification state** with the manifest: an offsite copy
  looks verified although no verify ran on that PBS. In the planner's model
  `Snap.verified` means "verified on this PBS"; the observer takes the
  provenance from the node in the verify task's UPID.
- **Prune one group:** `POST /admin/datastore/{store}/prune`, synchronous,
  needs `Datastore.Modify` (the groups are not owned by Sentinel's token).
  Prune *jobs* can only filter by namespace, not by group.
- **GC:** `POST /admin/datastore/{store}/gc`, needs `Datastore.Modify`.
  Abortable, but nothing is checkpointed. GC does not block backups. A pull
  running during GC is safe.
- **Schedules** on both products accept weekday+time and full dates.
- **Running tasks:** `GET /nodes/localhost/tasks?running=1` on PBS gives worker
  type and id (`backup` → `store:type/id`, `sync`, `verify_group`,
  `garbage_collection`, …); seeing other users' tasks needs `Sys.Audit`.
- **Backup job config** (`/cluster/backup`): `all`, `exclude`, `vmid`,
  `storage`, `schedule`, `enabled`, `comment`, `fleecing`. Creating/changing
  needs `Sys.Modify` on `/` and `Datastore.Allocate` on the storage.
- Existing code: production is read-only today (`proxmox.py`, `pbs.py` only
  GET). Per-guest settings live in `vm_policies`. Background work runs inside
  the one app process (`app/web/sync.py`); the restore queue is the existing
  pattern for "task runs detached on the host, UPID in Postgres, re-attach
  after restart". PBS connections are registered per cluster; one physical PBS
  can appear under several clusters.

## Approaches

1. **Conductor inside the existing app process, as its own module with a pure
   planner** (chosen). The planner is a function: observed state + settings +
   clock → list of actions. A thin executor performs the actions through the
   APIs. No extra container; matches the restore queue. The pure planner can be
   tested with simulated nights without touching production.
2. **Separate worker container sharing the database.** Isolates the conductor
   from the web process, but a deploy restarts both anyway, and restart safety
   is required regardless. More to operate for no gain now. The module boundary
   of approach 1 keeps this possible later.
3. **Agents/scripts on the nodes.** Contradicts the agentless design and puts
   state on the machines.

Offsite was also decided between two ways: a **second vzdump to the offsite
PBS** (destroys the dirty bitmap, every backup reads the whole disk) versus
**PBS pull sync** (chosen; it is also what happens today).

## The model

### What is configured, and where

| Level | Settings |
|---|---|
| Cluster | conductor mode (off / dry run / active); daily start time (default 18:30); default backup target; default offsite target (or none); default fleecing (storage or off) |
| Node | fleecing override |
| Guest | backup: cluster default / specific target / **none**; cadence: daily / weekly; offsite: cluster default / specific / **none**; fleecing override; retention override (replaces the namespace default completely; may be shorter or longer) |
| Datastore (on a PBS) | maintenance by Sentinel = prune, GC, verify (off / dry run / active); **slow** flag; GC interval (default 7 days); verify re-check age (default 30 days) |
| Namespace of a datastore | two retention defaults: one for daily guests, one for weekly guests |
| Offsite route (source PBS datastore/namespace → pulling PBS datastore/namespace) | allowed time windows; weekly cycle start; optional rate limit (default empty) |
| Cluster (additional) | weekly backup day (default Friday); end of night / start of working day (default 07:00) |
| PBS | maximum concurrent pulls per direction (default 1); defaults for all its datastores: GC interval, verify re-check age, retention for daily guests, weekly guests and offsite copies |
| App (settings tab *Run*) | defaults of all of the above that have a built-in value: retention, GC interval, verify age, daily start, night end, weekly day, route windows and cycle, pulls per direction |

**Inheritance.** What a level leaves empty it inherits: guest → namespace → PBS → app → built-in constant (retention); datastore → PBS → app → built-in (GC interval, verify re-check); cluster → app → built-in (times, weekly day); route → app → built-in (windows, cycle); PBS → app → built-in (pulls). The chain is one set of pure functions (`conductor/settings.py`) returning value and source; every empty field shows the inherited value in grey with its source as tooltip. The offsite retention (keep-last 4) applies to namespaces a sync writes into: namespace row → PBS `retention_offsite` → app → built-in.

- A **backup target** is a PVE storage of type PBS (which fixes PBS, datastore
  and namespace). A guest has exactly one.
- **Templates default to "no backup"**; all other guests default to the cluster
  default. "None" guests and templates can still be backed up by hand.
- **Prefill:** when the conductor is first enabled for a cluster, each guest's
  target and offsite are proposed from today's backup jobs
  (`vms.backup_storages`) and sync topology. Guests currently in two jobs with
  different targets are shown as a conflict for the operator to decide.
  Editing is per guest in the cluster's guest table with multi-select; datastore
  and route settings sit at the datastore in the topology view.
- Settings are edited where the thing is shown; there is no separate
  "rules" page and no second navigation row.

### Retention

PBS counts snapshots, not days. Retention belongs to the **namespace**, with
one default per cadence. Prefilled values:

- namespace that is a backup target: daily guests **keep-daily 30 +
  keep-monthly 6**, weekly guests **keep-weekly 5 + keep-monthly 6**;
- namespace that receives pulls (offsite): **keep-last 4** for both (four
  weekly copies). A guest backed up *directly* into such a namespace (e.g. a
  PBS VM) gets the same unless it has an override.

Resolution per backup group: the guest's override if set (it replaces the
default completely), else the namespace default for the guest's cadence.
A guest's override applies to its primary backup only; its offsite copy
follows the retention of the namespace the sync writes into. A group that
belongs to **no guest Sentinel knows** (deleted guest, guest moved to
another target, guest of a cluster not registered) gets the namespace's
daily default — the same treatment the old namespace-wide prune job gave it, so
nothing grows forever and nothing is pruned harder than before. Sentinel never
deletes whole groups. Prune never removes the newest snapshot of a group.

### Protected snapshots

PBS never prunes a snapshot marked `protected`, whoever starts the prune; Sentinel
relies on that and never deletes snapshots or groups itself. A sync does **not**
carry the flag, so Sentinel makes the offsite copy follow its source: a copy
whose source snapshot is protected gets protected (a duty of the offsite
datastore's switch). Sentinel removes only protections it set itself, and only
when the source snapshot still exists and is no longer protected. A protected
source snapshot without an offsite copy is reported, not fetched (a pull cannot
select one older snapshot).

### Resources and limits

- **Node:** one backup at a time.
- **Datastore, backups:** at most **2** concurrent backup writers, also on a
  datastore flagged slow (operator decision 2026-11-29: incremental backups write
  little; it was 1 before). Counted from the tasks actually running on the PBS
  (so backups of other clusters, emergency jobs and manual backups count too).
  The limit is per datastore: a PBS with two datastores can take 2 + 2.
- **Datastore, maintenance:** at most one of verify / GC at a time; prune never
  while GC runs.
- **Slow datastore:** only one *heavy* thing should run (backup, reading or
  writing sync, verify, GC) — with the exceptions that backups always start
  and a running sync or GC is not aborted for them (see priorities).
- **Sync line:** per PBS at most one pull **into** it and at most one pull
  **out of** it at a time (the line may be shared in opposite directions, never
  twice in the same direction). The number is a setting.

### Priorities

**Backup > sync > verify > GC.** Something overdue rises in rank for *starting*
and raises a warning; it never causes an abort that the table below does not
allow.

| Running | A backup becomes due on that datastore | Window ends / stop | Notes |
|---|---|---|---|
| Backup | — | finishes (stop: aborted) | never aborted by the planner |
| Sync | backup starts alongside, sync continues (also on slow datastores) | aborted at window end | not started if it predictably will not fit the window |
| Verify (one group) | fast datastore: continues alongside. Slow datastore: aborted, resumed later | aborted on stop | verified snapshots stay verified |
| GC | backup starts alongside | **never aborted**, not even on stop or window end | only started when nothing else heavy runs on the datastore; sync may start while it runs; verify and prune wait |
| Prune (one group) | n/a (seconds) | — | waits while GC runs |

This relaxes the earlier blanket rule "prune, GC, verify and sync exclude each
other": a GC can run for days and cannot be resumed, so letting it block the
weekly sync would cost a whole offsite week. Sync during GC is safe.

## Behaviour

### The control loop (level-triggered)

Every cycle (order of tens of seconds) and per opted-in cluster/datastore:

1. **Observe:** nodes (online, running vzdump tasks), guests (node, running,
   last start/stop), snapshots per group on target and offsite (time, verify
   state, encrypted), running PBS tasks, time, operator switches (pause, stop,
   maintenance).
2. **Plan:** the pure planner returns the actions to start now and the ones to
   abort (only as allowed above).
3. **Act:** start tasks, store UPID + what it was for, record the decision.

The database holds intent (settings), switches and history, never "where we
are in the night". A task Sentinel did not start (emergency job, manual, other
cluster) is simply observed and occupies its slot. If Sentinel crashes between
starting a task and storing its UPID, the next cycle sees the running task and
does not start a second one.

### Backups

- **Backup day:** runs from the cluster's start time to the next start time.
  A daily guest is **due** if it has no successful backup that *ended* within
  the current backup day. (A 24-hour backup that ends after the next start
  counts for that next day; the guest is not backed up back-to-back.)
- **Weekly guests** are due once per week, beginning with the evening run of the
  weekly backup day (default Friday), and are ordered **after** all due daily guests. If the next day starts
  while weeklies are still open, dailies go first again.
- **Order:** all due guests sorted by **expected duration, shortest first**;
  ties by oldest last backup. A guest is started when its node is idle and its
  target datastore has a free backup slot. Sorting globally per datastore (not
  per node) keeps the big guests last even when only one slot exists.
- **Expected duration:** from Sentinel's parsed vzdump history per guest — the
  typical incremental duration if the bitmap is expected to be intact, the last
  full-read duration otherwise. Bitmap expected intact = no guest stop/start
  since the last successful backup to the same target, and that snapshot still
  exists. No history → estimate from disk size and treat as long.
- **If the run does not finish in 24 h** it simply continues; a long guest
  blocks only its node and one slot.
- **Failure:** retry once at the end of that node's queue. A second failure
  marks the guest "needs attention" for this backup day, notifies, and the
  planner leaves it alone until the next backup day (new attempt) or a manual
  backup. The mark stays visible until acknowledged.
- **Unreachable target/PBS or PBS in maintenance:** guests for it wait; warn.
- **vzdump call:** snapshot mode, `remove=0`, fleecing resolved guest → node →
  cluster. PVE's own per-task mails are suppressed where the API allows;
  Sentinel reports.
- **Sentinel's own VM and PBS VMs** are ordinary guests. A PBS VM typically
  gets a remote PBS as target and offsite "none".

### Prune

Prune is a **datastore duty** (per-datastore switch), like GC and verify, and
is level-triggered: a group is pruned when it has a snapshot newer than its
last prune, whoever wrote it (Sentinel, a scheduled job of a cluster not yet
converted, a pull, a manual backup). In practice that is right after a backup
on the primary and right after a pull on the offsite side. Per group, with the
resolved retention. Deferred while GC runs on that datastore, and skipped for
a group whose restore test is running.

### Offsite sync

- **Weekly per guest.** Each route has a weekly cycle start (default Friday
  18:00). A guest with an offsite target is due if no pull for it succeeded in
  the current cycle.
- **Windows** (default, per route): Friday 18:00 → Monday 07:00, and Monday to
  Thursday 18:30 → 07:00. The weeknights are overflow for what the weekend did
  not finish. At window end running pulls are aborted.
- **What is pulled:** only the **newest snapshot that is verified and
  encrypted** (`transfer-last=1`, `verified-only`, `encrypted-only`). The
  backup just written is usually not verified yet, so the copy is normally the
  one before; that is accepted — line time is too scarce to wait. A guest with
  an offsite target whose snapshots are not encrypted is not synced and warned.
- **Order:** shortest expected first (from the last pull of that group); a pull
  that predictably will not fit the remaining window is not started.
- **Limits:** one pull per direction per PBS; on a slow source or target
  datastore a pull is only *started* when no backup or verify runs there. A
  running GC does **not** hold a pull back, on slow datastores either (a GC
  there can run for days and would otherwise cost an offsite week).
- A pull with no history, or one longer than any window, is started and warned
  about, not silently skipped.
- **Guests without offsite** (e.g. mirrored elsewhere) are a valid setting.

### Verify

- Configured and shown in Sentinel as one weekly-style duty per datastore, but
  **executed as one task per guest group**, one at a time per datastore, so it
  fills gaps and can stop at any group boundary.
- Scope: snapshots never verified, plus those verified longer ago than the
  re-check age (default 30 days) — `ignore-verified` + `outdated-after`. This
  holds for backup targets only. On a datastore a sync writes into, the pulled
  copy's manifest carries the *source's* verification state, so the executor
  must not rely on `ignore-verified` there. PBS applies that filter at every
  scope, also to a single named snapshot, so the call always carries
  `ignore-verified=false`: for the one snapshot not verified on this PBS, or —
  when several are open — for the whole group in one task (shared chunks are
  then read once). A successful verify that the observer still reports
  as unverified gets a back-off (`not_before`) and logs a provenance mismatch.
- Order: first the newest snapshot of guests with an offsite target (so
  something fresh and verified is ready at the cycle start), then the group
  with the oldest unverified/outdated snapshot.
- May run at any time, including alongside backups on fast datastores. On slow
  datastores it runs only when nothing else heavy runs, with one read thread,
  and is aborted when a backup needs to start.
- Applies to primary and offsite datastores alike.

### Garbage collection

Per datastore every GC interval (default 7 days), primary and offsite. Started
when due and nothing else heavy is running on the datastore (it will mostly
find its gap on weekday daytime). Never aborted. Overdue GC warns.

### Emergency jobs (dead-man's switch)

For every active cluster/datastore Sentinel **creates and owns** scheduled jobs
that approximate its configuration, marked in their comment as Sentinel's:

- **PVE backup jobs:** one per target storage and cadence (daily, weekly). The
  job for the cluster default target is "all except …" so guests created while
  Sentinel is away are still backed up; the others list their guests. Excluded
  everywhere: guests set to "no backup" and templates. Weekly guests are in the
  weekly job only. Fleecing as configured. These jobs **always send mail** —
  a firing emergency job is the alarm "Sentinel is gone".
  Accepted limitation: PVE cannot enforce the 2-writer limit; in an emergency
  all nodes write at once.
- **PBS sync job** per route: weekly, newest encrypted snapshot only
  (`transfer-last=1`, `encrypted-only`, *not* `verified-only` because no verify
  runs in an emergency), excluding guests without offsite. Accepted limitation:
  a PBS job has no window end.
- **PBS prune job** per namespace: only fires after **7 days** without
  Sentinel, with the most generous retention in force in that namespace
  (defaults and guest overrides), so it can never prune harder than Sentinel.
- No emergency GC or verify.

**Pushing:** while Sentinel is alive and can reach the cluster/PBS it keeps
moving each job's schedule ahead. The schedule is *changed*, never
deleted-and-recreated. Target fire times when Sentinel falls silent:

- **Daily emergency backup:** 2 hours after Sentinel's last sign of life if
  that moment lies in the night (between cluster start + 2 h and the end of
  night, default 07:00); otherwise at the next cluster start + 2 h. After that
  it recurs every day at cluster start + 2 h for as long as Sentinel is away.
- **Weekly emergency backup:** on the weekly backup day at cluster start + 2 h,
  every week, if Sentinel has been silent for 2 hours by then.
- **Emergency sync:** at the route's weekly cycle start + 2 h under the same
  condition.
- **Emergency prune:** daily, first time 7 days after the last sign of life.

How the schedules are shifted to achieve this is the builder's.

**Return:** when Sentinel comes back (or a cut-off cluster reconnects) it sees
emergency tasks that ran or are running, counts them as occupied slots, does
not back up again what already has a snapshot for the day, resumes pushing, and
reports "emergency operation from … to …".

**Drift guard:** any enabled backup/sync/prune/verify job or GC schedule on an
opted-in cluster/datastore that does not carry Sentinel's mark is a foreign job
and raises a warning.

### Pause, stop, continue

Both exist **per cluster and globally**, admin only. The per-cluster switch
covers that cluster's backups and the pulls of its routes — only tasks Sentinel
started for that cluster are affected, also on a PBS shared with others.
Datastore duties (prune, GC, verify) are held only by the **global** switch or
by "prepare for maintenance" on the PBS.

- **Pause** (with a time limit that the operator sets): start nothing new, let
  running tasks finish, keep pushing the emergency jobs. Ends by "continue" or
  when the limit expires.
- **Stop:** exactly what switching Sentinel off would do, plus aborting what it
  started (except GC). Sentinel stops pushing, so the emergency jobs take over
  after their 2 hours. Sentinel keeps its hands off until someone says
  "continue".

### Maintenance status and "prepare for maintenance" (PBS and PVE nodes)

At each PBS and each node a traffic light with the reasons:

- **Green:** nothing running, nothing due within the next hour.
- **Yellow:** only things that are cheap to interrupt are running — a verify
  group, a prune, **a backup** (it is redone cheaply thanks to the surviving
  bitmap).
- **Red:** a sync (delta is reloaded), a GC (shows runtime; "abort loses
  everything"), or a restore/restore test is running. Each line states what an
  interruption costs.

A PBS also counts as busy when another PBS is pulling *from* it. The panel
shows what is running, what is next and when, and a best-effort "probably free
from …".

**Prepare for maintenance** (per PBS / per node): start nothing new there, let
running tasks finish, report when it is free. Backups that become due wait.
Emergency jobs stay pushed. Ends with "continue" or automatically after a time
limit (default **2 hours**).

### Manual actions

- **Back up now** for any guest, including templates and "no backup" guests
  (to its target, else the cluster default). If slots are full: a warning, but
  allowed.
- **Manual restore:** warning if the datastore is busy, but allowed.
  **Automatic restore tests** go through the planner: they wait for a moment
  when their source datastore has no GC running and, on slow datastores,
  nothing else heavy, and never start on a PBS in maintenance.

### Notifications

Failures immediately through the existing notification system (a guest that
failed twice, emergency operation detected, foreign job, overdue GC/sync/verify,
unreachable target, unencrypted offsite guest, storage keep limit present).
The night's summary goes into the existing overview and weekly report. No new
mail per night.

## Opt-in, dry run and takeover

Two independent switches, each **off → dry run → active**:

- **per cluster:** backups and its offsite routes;
- **per datastore:** prune, GC and verify.

So a first cluster can go live without Sentinel taking over the GC of a
datastore that another, not yet converted, cluster still writes to.

- **Dry run:** the planner runs for real and records what it *would* start and
  when; nothing is written to PVE/PBS. Shown as a timeline next to what the
  scheduled jobs actually did.
- Takeover and hand back exist for **both** switches. For a datastore:
  Sentinel disables the datastore's GC schedule and its verify and prune jobs
  (remembering them, and taking the prune jobs' retention as the namespace
  default), and the drift guard watches that datastore from then on. Emergency
  prune jobs belong to the datastore switch; emergency backup and sync jobs to
  the cluster switch.
- **Dry run** overlays virtual tasks with estimated durations, so the timeline
  shows a whole plausible night instead of the same "would start" every cycle.
- **Takeover checklist** (cluster) before "active": extended rights present; no keep
  limits on the PVE storages (fix on click); every guest resolves to a target or
  "none"; ownership for pulls works; foreign jobs listed. Then one click:
  Sentinel **disables** (never deletes) the existing jobs, remembers which, and
  creates its emergency jobs.
- **Hand back:** re-enable exactly the jobs it disabled and remove its own.

### Rights

The conductor needs more than today's read-only tokens; the bootstrap scripts
get a conductor mode the operator runs once per cluster and PBS. Without the
rights the cluster stays monitoring-only and the UI says which right is missing.

- **PVE:** `VM.Backup`, `Datastore.AllocateSpace` (backup and fleecing
  storages), `Sys.Modify` on `/` and `Datastore.Allocate` on backup storages
  (emergency jobs, storage keep limits), task abort.
- **PBS:** `Datastore.Modify` (prune, GC), `Datastore.Verify`,
  `Datastore.Backup` + `Remote.Read` on pulling PBS, `Sys.Audit` (all tasks),
  rights to manage sync/prune job configs and abort tasks.

The exact minimal set, and how pull ownership is satisfied (Sentinel as group
owner vs. running through a Sentinel-owned sync job with the existing owner),
is the builder's to establish on a real PBS in stage 1.

## Navigation

```
BACKUP SENTINEL    Backup   Restore   Reports              (bell) (gear)  DE  (theme)  user (logout)
```

- Three **labelled** main items in the header; the active one highlighted.
  Notifications (bell) and settings (gear, admins) stay icons because they cut
  across the areas. Labels are translated like the rest of the UI.
- **Backup** = today's start page (clusters) and cluster pages, now including
  the conductor: a "run" box (what is running, what is next, pause / stop /
  continue), per-guest settings in the guest table, datastore/route settings
  and the maintenance light in the topology view.
- **Restore** = the restore page. **Reports** = the reports page.
- No second navigation row.
- The Backup item carries a state marker like Restore does today: running,
  paused, stopped, emergency operation.
- Connections, rights/bootstrap and the opt-in switches live in settings.
- Existing design rules apply (no underlined links, headings in the box border,
  layouts checked at real width, neutral default theme).

## Stages (each a release of its own)

1. **See and plan.** New navigation. Read *all* job configurations (PVE backup
   jobs, PBS sync/prune/verify jobs, GC schedules) and show collisions.
   Settings model with prefill. Planner + simulator. Dry-run timeline.
   Confirm the API assumptions above read-only on the pilot cluster.
2. **Maintenance.** Per-datastore switch: prune, GC, verify conducted by
   Sentinel while backups still come from the existing PVE jobs (the planner
   sees them as running tasks); datastore takeover/hand back, drift guard and
   emergency prune jobs; maintenance light and "prepare for maintenance" for
   PBS; global pause/stop.
3. **Backups.** Per-cluster switch: per-guest backups, retry, emergency backup
   jobs, per-cluster pause/stop/continue, node maintenance, "back up now",
   takeover and hand back.
4. **Offsite.** Routes, windows, per-guest pulls, emergency sync jobs.
5. **Restore tests in the planner**, and reporting of conductor activity in the
   existing reports.

An ADR records the reversal of "production is read-only". The feature is
marked experimental until it has run for some weeks on the pilot.

## Testing

- The planner is pure and is tested with **simulated nights**: nodes failing,
  guests migrating, a 24-hour guest, windows ending mid-pull, Sentinel
  "restarting" between any two cycles, emergency tasks appearing, a PBS in
  maintenance, slow datastores with one slot.
- The executor is tested against fake PVE/PBS APIs.
- Nothing is started on production before the dry run on the pilot matches
  expectations. Restore runs are never started by the builder.

## Left to the builder

- Module, table and column names; cycle length; the exact push mechanism for
  emergency schedules; the duration-estimate formula; UI layout details within
  the existing design language.
- Whether `transfer-last=1` combined with `verified-only` really yields "the
  newest verified snapshot" (and not "nothing" when the newest is unverified).
  If it does not, find the nearest behaviour that keeps the stated intent:
  newest verified + encrypted snapshot, never wait for verification.
- The minimal rights and the pull-ownership solution (see *Rights*).
- How one physical datastore registered under several clusters is recognised as
  the same resource (the running-task view per PBS should make this natural).
- Keeping README, admin/user docs and the wiki page current with each stage.
