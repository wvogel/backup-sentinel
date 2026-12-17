# GC now — design

**Why.** A datastore fills up and a garbage collection would help, but Backup Sentinel starts a GC only after its
interval. Starting it by hand on the PBS works, but bypasses the one rule that matters: a GC deletes the chunks
an interrupted pull has fetched so far.

**What.** A button *GC now* in the dialog of an active datastore (admins). The click makes the GC due at once.
Nothing else changes: it starts when the datastore is idle, waits for an interrupted pull, for the back-off after
a failed GC, and is held by stop, pause and PBS maintenance. The dialog names what it waits for and lets the
request be taken back. It expires after 24 hours. No time of day, no comment, no notification of its own (a
failed GC is notified already).

**Non-goals.** Overriding the pull hold; aborting anything for the GC; a GC on a datastore Backup Sentinel does
not conduct (its own schedule or the PBS UI start that one).

**Approaches.**
1. *A timestamp on the datastore row that makes the GC due* (chosen): one column, one condition in the planner,
   every rule and every display of "due" keeps working.
2. A request table like the backups on request: provenance per task and a history, but there is nothing to record
   beyond the GC task itself, which is listed already.
3. Starting the GC from the route directly: immediate, but outside the planner and therefore outside its rules.

**As built.** `conductor_datastore.gc_requested_at` (migration 55); `gc_request.open_request`; the observer sets
`Datastore.gc_requested_at`; `planner._gc_interval_passed` returns true for it (after the back-off check);
`planner.gc_hold` gives the reason it does not start; `ds_health.gc_times` carries `requested` and `wait`;
`POST /conductor/datastore/gc-now` and `…/withdraw` (409 when not active or a GC runs); box in
`templates/_conductor_datastore.html`.
