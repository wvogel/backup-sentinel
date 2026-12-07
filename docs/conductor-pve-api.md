# PVE API calls of the conductor (stage 2, task 9d)

What Backup Sentinel writes to a Proxmox VE cluster in stage 2, and what the PVE API says about it. Exactly one
thing: switching off PVE's own pruning on the PBS ("In PVE abstellen") and putting it back
("PVE-Aufbewahrung wiederherstellen"). The only module that sends is
`app/services/conductor/pve_write.py`; `tests/fake_pve.py` implements exactly this sheet. Example names only
(`pve-berlin`, storage `pbs-a`, job `backup-1`).

**Source of every fact: schema** - the public API viewer data `https://pve.proxmox.com/pve-docs/api-viewer/apidoc.js`
as served on 2026-11-29 (PVE 9.x) - or, where the schema is silent, the PVE source (marked *source*:
`pve-manager` `PVE/API2/Backup.pm` read; `pve-storage` `PVE/API2/Storage/Config.pm` *recalled*, not re-read).
Seen live is marked as such; the rest is not seen live yet. Paths are relative to `/api2/json`; parameters form-encoded by
`api_client.api_send`. The token header is `PVEAPIToken=<user>@<realm>!<token name>=<secret>`.

## Calls

| Call | Parameters | Privilege (ACL path) | Answer |
|---|---|---|---|
| **List storages** `GET /storage` | `type`? | `Datastore.Audit` **or** `Datastore.AllocateSpace` on `/storage/<id>` (a storage without either is left out) | every storage's full config, built exactly as the single read builds it (*source* pve-storage `API2/Storage/Config.pm`: `index` and `read` both return `api_storage_config`), so with `prune-backups` / `maxfiles` and storage.cfg's `digest`. The sync and the readiness row take each storage's retention from here (since v3.42.1); the single read stays inside the writer |
| **Read a storage** `GET /storage/{storage}` | none | `Datastore.Allocate` on `/storage/{storage}` | the storage's config (`type`, `content`, `datastore`, `server`, `prune-backups`?, ...). The schema says only "object". *Source (recalled)*, and **seen live (PVE 9)** for the digest: PVE adds `storage` and storage.cfg's `digest` (SHA-1, 40 hex) INTO the data. An unknown storage: an error ("storage '<id>' does not exist") |
| **Change a storage** `PUT /storage/{storage}` | the properties of the storage's TYPE (schema: `oneOf` by `type`; for `pbs`: `content`, `disable`, `encryption-key`, `fingerprint`, `master-pubkey`, `max-protected-backups`, `namespace`, `nodes`, `password`, `port`, `prune-backups`, `username`), plus `delete` (pve-configid-list) and `digest` ("Prevent changes if current configuration file has a different digest", maxLength 64). No `type`, no `maxfiles` (gone from the schema) | **`Datastore.Allocate` on `/storage`** (not on `/storage/{storage}`) | `{storage, type, config?}`. *Source*: merges - properties not sent stay as they are |
| **Read a backup job** `GET /cluster/backup/{id}` | none | `Sys.Audit` on `/` | the job's config with `id` (`storage`, `schedule`, `vmid`/`all`/`pool`, `mode`, `prune-backups`?, `next-run`, ...). **No digest** (schema and *source*). An unknown id: an error ("no such vzdump job", *source*) |
| **Change a backup job** `PUT /cluster/backup/{id}` | every job property of the schema (all optional), `delete`; **no `digest`** (the schema has none) | `Sys.Modify` on `/`, **and `Datastore.Allocate` on `/storage/<the job's storage>`** (*source* `update_job`, checked for a non-root user; `tmpdir`, `dumpdir`, `script` additionally only for `root@pam`). *Source*: `update_job` refuses a job with `dumpdir`; a PUT on a legacy `vzdump.cron` job (its GET has no `type: vzdump`) rewrites it into `jobs.cfg` (schedule converted) - Backup Sentinel's writer refuses such a job | `null` |
| **Rights of the token** `GET /access/permissions` | `path` (optional: "Only dump this specific path"), `userid` (optional) | every user/token may read its own | `{path: {privilege: propagate}}` - a privilege that is listed is granted (the value is the propagate bit, not a grant flag) |

### `prune-backups` (schema)

A property string, format `prune-backups`:
`[keep-all=<1|0>] [,keep-daily=<N>] [,keep-hourly=<N>] [,keep-last=<N>] [,keep-monthly=<N>] [,keep-weekly=<N>] [,keep-yearly=<N>]`.
`keep-all` "Keep all backups. Conflicts with the other options when true." On a backup job:
"Use these retention options instead of those from the storage configuration"; the job PUT's schema states the
default as `keep-all=1`.

**Seen live (PVE 9, 2026-11-29):** `GET /cluster/backup` answers a job's `prune-backups` as a JSON OBJECT with
STRING values (`{"keep-daily": "30", "keep-hourly": "24", "keep-monthly": "12", "keep-yearly": "10"}`), as the
job GET's return schema describes it; `GET /storage/<id>` answers a storage's as a property STRING
(`"keep-all=1"`) and carries a `digest`. Backup Sentinel reads both shapes, remembers the original in one canonical
property-string form (keep-all first, then last, hourly, daily, weekly, monthly, yearly) plus the raw value as
read, and always SENDS the property string (the PUT schema's type is `string`).

### The two traps, and what Backup Sentinel does

- **Does a job PUT reset what is not sent?** No, not on any PVE Backup Sentinel supports (8.2 and newer). *Source*
  `update_job`: for each sent key `$job->{$k} = $param->{$k}`, deletions only from `delete`; everything else of
  the job stays (it also normalises `all`/`exclude`/`pool`/`vmid` among themselves, from the job's own values).
  So Backup Sentinel sends ONLY `prune-backups` (or `delete=prune-backups`) - and does NOT send the job back in full:
  resending would carry read-only fields (`next-run`), deprecated ones, and `script`/`dumpdir`/`tmpdir`, which
  PVE refuses from anyone but `root@pam`. The job is read first all the same (it must exist and be this job);
  the fake merges exactly like the source, so a test would show a writer that loses properties.
- **"No retention" on a job is not "keeps everything".** A job without its own `prune-backups` falls back to the
  STORAGE's. Switching off therefore always SETS `prune-backups=keep-all=1` on the object, never deletes the
  property. Restore sets the remembered original string, or deletes the property only where it was absent
  originally.

### Guards

- Storage: the digest of the read goes with the write (PVE refuses a change made in between: 400). Only a
  storage of type `pbs`, and not one with the legacy `maxfiles` (Backup Sentinel leaves that to the admin).
- Job: PVE has no digest; the read comes right before the write.
- Restore only from `keep-all=1` (what Backup Sentinel set); anything else is a human's change and is not overwritten.
- After the write the object is read again; that value is stored at once (the box does not wait for the sync).

## Rights

Backup Sentinel's PVE user `backup-sentinel@pve` has the custom role `BackupSentinelBackupList` on `/` (propagating)
plus `PVEAuditor`; its token is made with `--privsep 0` (the token has the user's rights).
`proxmox-bootstrap.sh --conductor` adds `Datastore.Allocate` and `Sys.Modify` to that role (on `/`, so also on
`/storage`, `/storage/<id>` and every other storage - PVE has no ACL that limits `Datastore.Allocate` to the
`prune-backups` property; Backup Sentinel has no call that changes anything else); `--conductor --revoke` removes
exactly these two, `--dry-run` prints and changes nothing. Re-running the normal onboarding sets the role's
privileges back to the base list (`pveum role modify` without `--append`): run `--conductor` again after it.

The box asks `GET /access/permissions?path=/storage`, `?path=/storage/<id>` (storage) and `?path=/` (job), at
most once a minute per cluster.

## Stage 3: backups

From stage 3 on Backup Sentinel starts each guest's backup itself on a cluster an admin switched to *active*, takes over
(disables) the cluster's backup jobs and creates its own emergency backup jobs. The writer is still
`app/services/conductor/pve_write.py` (its users: `backup_exec.py`, `cluster_takeover.py`, `emergency_backup.py`);
the reads are in `app/services/pve_tasks.py` (GET only, one try, 8 s). Marks: *schema* (the API viewer data,
PVE 9.x), *source* (pve-manager `PVE/API2/VZDump.pm`, `PVE/VZDump.pm`, `PVE/API2/Backup.pm`, `PVE/Jobs.pm`,
`pve-docs` `pve_cal.adoc`, read 2026-11-28), *seen live* (four PVE 9.2 clusters, 2026-11-29; names invented here).

| Call | Parameters | Privilege | Answer |
|---|---|---|---|
| **Start a backup** `POST /nodes/{node}/vzdump` | Backup Sentinel sends exactly `vmid`, `storage`, `remove=0`, `lockwait=1`, `mode`, and where the guest's job had them `notes-template`, `performance`, `bwlimit`, `fleecing`; no `notification-mode` (PVE 9.2 refuses `none` for a single backup, v3.43.8). Never `job-id` (root only, *source*), `prune-backups` (needs `Datastore.Allocate` on the storage, *source*), `all`, `pool`, `stop`, `ionice`, `script`, `dumpdir`, `tmpdir` | `VM.Backup` on the guest, `Datastore.AllocateSpace` on the storage (and on the fleecing storage); `bwlimit`/`performance`/`ionice` need **`Sys.Modify` on `/`** (*source* `assert_param_permission_common`) | a UPID `UPID:<node>:<pid>:<pstart>:<start>:vzdump:<vmid>:<user>:` - the id is the VMID for ONE guest (*source* `$taskid = $local_vmids->[0]`). **`"OK"` and no task** when the guest is on another node (*source*: "silent exit if specified VMs run on other nodes") |
| **Running / finished tasks** `GET /nodes/{node}/tasks` | `source=active\|archive\|all`, `typefilter`, `vmid`, `since`, `limit`, `start`, `userfilter` | own tasks, or all with `Sys.Audit` on `/nodes/{node}` | rows `upid, node, pid, pstart, starttime, type, id, user` (+ `endtime, status` once finished). *Seen live*: a scheduled job's run has `id ""`, UPID `…:vzdump::root@pam:`, user `root@pam`; statuses `OK`, `WARNINGS: <n>`, `job errors` |
| **One task** `GET /nodes/{node}/tasks/{upid}/status` | - | as above | *seen live*: `{status: "stopped", exitstatus: "OK" \| "WARNINGS: 2" \| "job errors", id, type, node, user, starttime, pid, pstart, upid}`; `status: "running"` while it runs (schema) |
| **Abort a task** `DELETE /nodes/{node}/tasks/{upid}` | - | the task's owner, else `Sys.Modify` on `/nodes/{node}` (schema) | `null`; the task ends `interrupted by signal` (*source* the worker's signal handler) |
| **Guests** `GET /cluster/resources?type=vm` | `type` | `VM.Audit` per guest | rows `vmid, node, type, name, status`, `template` 1 (only a template), `lock` (only while set) - **[fact 4]** field values not seen live yet |
| **Node clock** `GET /nodes/{node}/time` | - | `Sys.Audit` on `/nodes/{node}` | *seen live* `{localtime, time, timezone: "Europe/Berlin"}` |
| **Version** `GET /version` | - | any | `{version: "9.2.18", release, repoid}` |
| **A fleecing storage's preallocation** `PUT /storage/{storage}` (v4.20.0) | Backup Sentinel sends exactly `preallocation=off` and the `digest` of the read before it, on a file-based storage (`dir`, `nfs`, `cifs`, `glusterfs`, `btrfs`) the cluster's settings use for fleecing; only on the operator's click | `Datastore.Allocate` on the storage | nothing (`null`); the storage is read again (*source*: `preallocation` is an option of PVE::Storage::DirPlugin, default `metadata` for qcow2; not verified against a live PVE) |
| **Backup jobs** `GET /cluster/backup`, `GET /cluster/backup/{id}` | - | `Sys.Audit` on `/` | *seen live*: ids `backup-<hex>-<hex>` and bare UUIDs; `enabled` 0/1 (a disabled job keeps `next-run`); `all: 1` + `exclude: "1401,1105"` or `vmid: "114,115"` (comma strings); `fleecing` and `performance` as JSON OBJECTS (`{"enabled": 1, "storage": "local-lvm"}`, `{"max-workers": "4"}`); `prune-backups` an object with string values; `notes-template`, `notification-mode`, `mailnotification`, `mailto`, `compress`, `bwlimit`, `repeat-missed`, `comment`, `next-run` |
| **Switch a job on/off** `PUT /cluster/backup/{id}` | Backup Sentinel sends only `enabled=0\|1` (merge, see stage 2) | `Sys.Modify` on `/`, `Datastore.Allocate` on the job's storage (*source*) | `null` |
| **Create a job** `POST /cluster/backup` | the job properties; Backup Sentinel always sends `id` (PVE would make one up) | **`Sys.Modify` on `/` and `Datastore.Allocate` on the storage** (*source* `assert_param_permission_create`) | `null` (*source*); an existing id: `Job '<id>' already exists` |
| **Delete a job** `DELETE /cluster/backup/{id}` | - | as create | `null`; Backup Sentinel deletes only its own (`bs-emg-` and the comment mark) |
| **Calendar check** `GET /cluster/jobs/schedule-analyze` | `schedule`, `starttime`, `iterations` | any | `[{timestamp, utc}]` - the next events after `starttime` |

**Facts from the source the executor relies on:**

- vzdump takes the node's lock `/var/run/vzdump.lock` and waits `lockwait` minutes for it (the node default is
  180, seen live also as the string "360"); then it fails `can't acquire lock '/var/run/vzdump.lock' - got
  timeout` (*source* `getlock`). Backup Sentinel sends `lockwait=1`: a node a foreign vzdump holds ends Backup Sentinel's run
  within a minute as **node busy** - not a failed attempt.
- A guest that fails makes the task end `job errors` (*source* `die "job errors\n" if $errcount`).
- **The node's vzdump defaults carry `remove: 1` and the storage's `prune-backups`** (*seen live*
  `/nodes/{node}/vzdump/defaults?storage=…`): without `remove=0` PVE prunes the group after the backup by the
  storage's rule, and a failed PVE prune marks a good backup as failed (*seen live*: `error pruning backups` after
  `missing Datastore.Modify|Datastore.Prune`). Backup Sentinel always sends `remove=0` (pruning is Backup Sentinel's, stage 2).
- A token's task carries `user@realm!token` in `user` and in the UPID (schema; not seen live yet: **[fact 3]**).
- `notification-mode` is in the PVE 9 schema (`auto | legacy-sendmail | notification-system | none`); Backup Sentinel's
  own runs send none at all (PVE 9.2 refuses `none` for a single backup, v3.43.8), so PVE's own notification
  system reports them like any backup.

**Today's token rights (seen live, four clusters):** `VM.Backup`, `Datastore.AllocateSpace`, `Datastore.Audit`,
`Sys.Audit`, … - **not** `Sys.Modify`, **not** `Datastore.Allocate`. `proxmox-bootstrap.sh --conductor` adds exactly
these two; until it ran, the takeover checklist blocks (creating the emergency jobs needs both, `performance` /
`bwlimit` need `Sys.Modify`).

**Emergency backup jobs** (Backup Sentinel's own, `bs-emg-<d|w>-<sha1(storage)[:10]>`, comment `backup-sentinel
emergency backup - do not edit`): a schedule `YYYY-MM-DD..<last day of month> HH:MM` (weekly
`<wkd> YYYY-MM-DD..<last> HH:MM`) in the node's time zone, checked with `schedule-analyze` before every write.

**Open (built against the default named, to be checked live, `live-facts-needed.md`):**
[fact 2] the exit text of a vzdump that gave up on the node lock (default: contains `can't acquire lock` = node
busy); [fact 3] a token task's `user` (default: both `user@realm` and `user@realm!token` with the connection's
token); [fact 4] `/cluster/resources` field values (default: `node`, `template` 1, any `lock` = do not start);
[fact 5] which calendar forms PVE accepts for the emergency jobs (default: the day range, verified every write;
refused → nothing written, readiness says so); [fact 6] whether `notification-mode=notification-system` reaches a
person (default: readiness asks the admin to check).
