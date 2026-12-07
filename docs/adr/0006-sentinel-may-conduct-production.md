# ADR-0006: Backup Sentinel may conduct production (opt-in)

## Status

Accepted. Stage 2 (v3.42.0) puts it into effect for PBS datastores: a datastore can be switched to *active*, and Backup Sentinel then runs prune, garbage collection and verify there. Stage 3 (v3.43.0) adds clusters: a cluster switched to *active* has its guests' backups started by Backup Sentinel on PVE, after a checked takeover of its PVE backup jobs (handed back on a click), with emergency backup jobs of its own. Stage 4 (v3.44.0) adds offsite routes: a route an admin switches to *active* is pulled by Backup Sentinel itself through own sync jobs without schedule, after a checked takeover of its sync jobs (handed back on a click). Opt-in; start with one cluster, datastore or route you can restore from. Stage 5 (v4.0.0) gates restore tests: a scheduled restore test reading from an active datastore starts only when the planner allows it (the restore queue asks it as its last check and can only wait); nothing new is written to PVE or PBS, and no restore is started that the restore queue would not have started anyway. With v4.0.0 Backup Sentinel conducts the backups completely.

## Context

Until v3.42.0 Backup Sentinel was a monitor: it reads Proxmox VE and Proxmox Backup Server, reports and warns, and never starts anything on them. The only thing it ever writes to a Proxmox system is the automated restore test, and that runs on a scratch host of its own, never on production.

The backups themselves are started by scheduled jobs on PVE and PBS (backup, sync, prune, garbage collection, verify). Each of them is correct alone, but nobody plans them together: a verify runs while the backup window needs the datastore, a garbage collection starts during a sync, two guests of one node back up at the same time. Backup Sentinel knows all of it (it reads every job, task and snapshot) and could decide better, but starting and aborting tasks on production is a different kind of trust than watching them. It needs rights that are not read-only, it can do harm, and an operator has to be able to see what it would do before it does it.

Options considered:
1. **Stay a monitor** — safe, but the collisions stay.
2. **Take over at once, for everything** — one switch, no way to look first; a bad plan acts on production the first minute.
3. **Opt-in, stepwise, with a stage that only shows** — per cluster and per datastore, from off through a read-only dry run to active.

## Decision

Backup Sentinel may conduct production, but only where an operator switched it on, in three steps per cluster and per datastore:

- **off** — Backup Sentinel monitors only (the default).
- **dry run** — Backup Sentinel plans every minute as if it were in charge and records what it **would** start, with the reason; nothing is started, aborted or changed on PVE or PBS. The dry run is shown next to what the scheduled jobs really do (the box *Dry run* in the cluster's *Run* tab) so the operator can compare before trusting it.
- **active** — Backup Sentinel starts and aborts tasks itself, takes the work over from the scheduled jobs and hands it back on request (take-over and hand-back, emergency jobs). Since v3.42.0 this exists for a **datastore** (prune, GC, verify), since v3.43.0 for a **cluster** (its guests' backups) and since v3.44.0 for an **offsite route** (its pulls, by the route's own switch); since v4.0.0 scheduled restore tests from an active datastore wait for the planner.

The cluster's switch gates what belongs to its guests (backups and the syncs they need); a datastore's switch gates what belongs to the datastore (verify, garbage collection, prune). The planner is a pure function of the observed state. Writes towards PBS are confined to one module (`app/services/conductor/pbs_write.py`) that only the executor, the takeover and the emergency-job code may use (stage 4: also the pull code, the route takeover and the emergency sync job), and a test fails if anything else in `app/` can reach a write call. Towards PVE, apart from the backups of a cluster switched to active (stage 3, below), there is exactly one exception, independent of any switch: `app/services/conductor/pve_write.py`, the second allow-listed writer, sets ONE property, `prune-backups`, on a PBS storage or a backup job (to `keep-all=1`, or back to the remembered original), and only when an admin clicks *Switch off in PVE* or *Restore PVE's retention*; the original is remembered before the write and can be restored. Everything else stays read-only: the observer and the dry run use nothing but GET.

What stage 2 writes, and only on an active datastore:

- it **starts** a prune of one backup group (with the retention that applies to it), a garbage collection and a verify of one group, and **aborts** only a verify it started itself;
- at take-over it **disables** the datastore's prune jobs, verify jobs and GC schedule and remembers each original; at hand-back it restores exactly those (a job changed on the PBS meanwhile is reported, not overwritten);
- it **creates, moves and deletes** its own emergency prune jobs (one per namespace, marked as Backup Sentinel's), so that something prunes if Backup Sentinel is gone;
- it **protects** the offsite copy of a protected snapshot, and removes only a protection it set itself.

What stage 3 writes, and only for a cluster switched to active: it **starts** one vzdump per guest to its one target and **aborts** only a backup it started itself (on stop); at take-over it **disables** the cluster's PVE backup jobs and remembers each, at hand-back it restores exactly those; it **creates, moves and deletes** its own emergency backup jobs.

What stage 4 writes, and only for a route switched to active: it **creates, prepares, runs, aborts and deletes** its own pull slot jobs without schedule (one group per run, as the group's owner, `remove-vanished` never sent); at take-over it **removes** the schedule of the route's sync jobs and remembers each, at hand-back it restores exactly those; it **creates, moves and deletes** the route's emergency sync job.

What it writes to PVE, on an admin's click only and whatever the switches say: `prune-backups` of one PBS storage (`PUT /storage/<id>`, with PVE's digest) or one backup job (`PUT /cluster/backup/<id>`) — `keep-all=1`, or the remembered original back (or the property deleted where there was none). Nothing else on PVE.

What stage 2 never does: start a backup or a sync (a backup only on a cluster switched to active, stage 3; a pull only on a route switched to active, stage 4); delete a snapshot or a group by name (snapshots go only through PBS's own prune with a retention that is never harsher than the resolved one); abort a garbage collection or a task it did not start; change a job that is not its own, except the disabling and restoring at take-over and hand-back; write to PVE beyond that one property on an admin's click; act on a datastore that is not active. A group whose retention is not certain, a guest without a backup target and a namespace without a retention are not pruned.

**Rights.** PBS has only built-in roles; `Datastore.Modify` (prune, GC) exists only in `DatastoreAdmin`. The existing token and its user therefore get `DatastoreAdmin` on `/datastore/<store>` of each conducted datastore, through `pbs-bootstrap.sh --conductor <store>…` (never on `/`; `--revoke` takes it back). The role could also delete snapshots and groups; Backup Sentinel has no call that does, and the scripts, the readiness box and the confirm box say so plainly.

On PVE, the button *Switch off in PVE* needs `Datastore.Allocate` and `Sys.Modify`; `proxmox-bootstrap.sh --conductor` adds exactly these two to Backup Sentinel's PVE role (on `/`, so on every storage; `--revoke` removes them, `--dry-run` changes nothing). They could create, change and delete any storage and change the nodes' network, DNS, time and repositories; Backup Sentinel uses them for nothing but the two calls above, and the script and the docs say so. Until they are there the button is disabled and names what is missing.

## Consequences

**Positive:**
- The operator sees, per node and datastore and in words, what Backup Sentinel would have done at each moment, next to what really happened, before it may act
- Opting in per cluster and per datastore keeps the blast radius small and lets one site start while another watches
- Dry run needs no new right beyond reading all tasks of a PBS (`Sys.Audit`); a PBS or node that cannot be read is planned for not at all
- Nothing changes on an existing installation until an admin activates a datastore; the switch is checked (in dry run, rights, retention compared with today's jobs; the operator removed the 24 h minimum of dry run on 2026-11-29) and can be handed back on a click, which restores what was disabled
- The collisions of prune, GC and verify on one datastore end for the datastores Backup Sentinel conducts (one heavy thing at a time, prune never during GC, GC never aborted)

**Negative:**
- Once active, Backup Sentinel is a single point of failure for the prune, GC and verify it took over: if it is down, none of them runs. The dead-man's switch covers only prune: an emergency prune job per namespace fires once, 7 days after Backup Sentinel's last sign of life, with the most generous retention (not daily, as a calendar expression for "from a date, then daily" does not exist). There is no emergency GC or verify, and a datastore not pruned, garbage collected or verified for weeks is the price of an outage
- Active mode needs more than read rights on PBS: the role `DatastoreAdmin` on each conducted datastore, which could also delete snapshots and groups. It is granted to the same token the monitoring uses (a token's rights are the intersection with its user's), so a stolen token can do more than before on those datastores, and Backup Sentinel's own safety is only in what it never calls. The real protection against a compromised Backup Sentinel is immutable or offsite storage, an operations task outside this project
- The takeover disables the operator's existing jobs; a job changed on the PBS in the meantime cannot be restored automatically and is reported for a manual decision
- The dry run is an approximation of what active mode will do (a pull's duration is not recorded per guest, a store-wide prune counts for every group); it shows when Backup Sentinel would act, not the exact outcome

**Neutral:**
- Since v4.0.0 every part of the conductor is in place; it stays opt-in per cluster, datastore and route (start with one you can restore from)
- The decisions of the dry run live in the database for 14 days and are not part of the audit log
