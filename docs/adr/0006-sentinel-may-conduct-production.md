# ADR-0006: Sentinel may conduct production (opt-in)

## Status

Accepted

## Context

Backup Sentinel has been a monitor so far: it reads Proxmox VE and Proxmox Backup Server, reports and warns, and never starts anything on them. The only thing it ever writes to a Proxmox system is the automated restore test, and that runs on a scratch host of its own, never on production.

The backups themselves are started by scheduled jobs on PVE and PBS (backup, sync, prune, garbage collection, verify). Each of them is correct alone, but nobody plans them together: a verify runs while the backup window needs the datastore, a garbage collection starts during a sync, two guests of one node back up at the same time. Sentinel knows all of it (it reads every job, task and snapshot) and could decide better, but starting and aborting tasks on production is a different kind of trust than watching them. It needs rights that are not read-only, it can do harm, and an operator has to be able to see what it would do before it does it.

Options considered:
1. **Stay a monitor** — safe, but the collisions stay.
2. **Take over at once, for everything** — one switch, no way to look first; a bad plan acts on production the first minute.
3. **Opt-in, stepwise, with a stage that only shows** — per cluster and per datastore, from off through a read-only dry run to active.

## Decision

Sentinel may conduct production, but only where an operator switched it on, in three steps per cluster and per datastore:

- **off** — Sentinel monitors only (the default).
- **dry run** — Sentinel plans every minute as if it were in charge and records what it **would** start, with the reason; nothing is started, aborted or changed on PVE or PBS. The dry run is shown next to what the scheduled jobs really do (the box *Dry run* in the cluster's *Run* tab) so the operator can compare before trusting it.
- **active** — Sentinel starts and aborts tasks itself, takes the work over from the scheduled jobs and hands it back when it cannot do it (emergency jobs, take-over and hand-back). This step arrives later and is not part of what is released so far.

The cluster's switch gates what belongs to its guests (backups and the syncs they need); a datastore's switch gates what belongs to the datastore (verify, garbage collection, prune). Dry run and everything released so far is read-only: the planner is a pure function of the observed state, and a test fails if the observer or the dry run uses anything but a GET towards PVE or PBS.

## Consequences

**Positive:**
- The operator sees, per node and datastore and in words, what Sentinel would have done at each moment, next to what really happened, before it may act
- Opting in per cluster and per datastore keeps the blast radius small and lets one site start while another watches
- Dry run needs no new right beyond reading all tasks of a PBS (`Sys.Audit`); a PBS or node that cannot be read is planned for not at all

**Negative:**
- Once active, Sentinel is a single point of failure for the backups it took over: if it is down, nothing starts. The take-over therefore needs a dead-man's switch (the scheduled jobs come back when Sentinel stops reporting) and an explicit hand-back — not built yet
- Active mode will need more than read rights on PVE and PBS (starting and aborting backups, sync and verify), which widens what a stolen token can do; those privileges will be separate from the monitoring token
- The dry run is an approximation of what active mode will do (a pull's duration is not recorded per guest, a store-wide prune counts for every group); it shows when Sentinel would act, not the exact outcome

**Neutral:**
- The conductor is experimental until active mode has run on production for a while; the interface says *dry run*, never *active*, until then
- The decisions of the dry run live in the database for 14 days and are not part of the audit log
