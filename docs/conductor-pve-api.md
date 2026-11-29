# PVE API calls of the conductor (stage 2, task 9d)

What Sentinel writes to a Proxmox VE cluster in stage 2, and what the PVE API says about it. Exactly one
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
| **Change a backup job** `PUT /cluster/backup/{id}` | every job property of the schema (all optional), `delete`; **no `digest`** (the schema has none) | `Sys.Modify` on `/`, **and `Datastore.Allocate` on `/storage/<the job's storage>`** (*source* `update_job`, checked for a non-root user; `tmpdir`, `dumpdir`, `script` additionally only for `root@pam`). *Source*: `update_job` refuses a job with `dumpdir`; a PUT on a legacy `vzdump.cron` job (its GET has no `type: vzdump`) rewrites it into `jobs.cfg` (schedule converted) - Sentinel's writer refuses such a job | `null` |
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
(`"keep-all=1"`) and carries a `digest`. Sentinel reads both shapes, remembers the original in one canonical
property-string form (keep-all first, then last, hourly, daily, weekly, monthly, yearly) plus the raw value as
read, and always SENDS the property string (the PUT schema's type is `string`).

### The two traps, and what Sentinel does

- **Does a job PUT reset what is not sent?** No, not on any PVE Sentinel supports (8.2 and newer). *Source*
  `update_job`: for each sent key `$job->{$k} = $param->{$k}`, deletions only from `delete`; everything else of
  the job stays (it also normalises `all`/`exclude`/`pool`/`vmid` among themselves, from the job's own values).
  So Sentinel sends ONLY `prune-backups` (or `delete=prune-backups`) - and does NOT send the job back in full:
  resending would carry read-only fields (`next-run`), deprecated ones, and `script`/`dumpdir`/`tmpdir`, which
  PVE refuses from anyone but `root@pam`. The job is read first all the same (it must exist and be this job);
  the fake merges exactly like the source, so a test would show a writer that loses properties.
- **"No retention" on a job is not "keeps everything".** A job without its own `prune-backups` falls back to the
  STORAGE's. Switching off therefore always SETS `prune-backups=keep-all=1` on the object, never deletes the
  property. Restore sets the remembered original string, or deletes the property only where it was absent
  originally.

### Guards

- Storage: the digest of the read goes with the write (PVE refuses a change made in between: 400). Only a
  storage of type `pbs`, and not one with the legacy `maxfiles` (Sentinel leaves that to the admin).
- Job: PVE has no digest; the read comes right before the write.
- Restore only from `keep-all=1` (what Sentinel set); anything else is a human's change and is not overwritten.
- After the write the object is read again; that value is stored at once (the box does not wait for the sync).

## Rights

Sentinel's PVE user `backup-sentinel@pve` has the custom role `BackupSentinelBackupList` on `/` (propagating)
plus `PVEAuditor`; its token is made with `--privsep 0` (the token has the user's rights).
`proxmox-bootstrap.sh --conductor` adds `Datastore.Allocate` and `Sys.Modify` to that role (on `/`, so also on
`/storage`, `/storage/<id>` and every other storage - PVE has no ACL that limits `Datastore.Allocate` to the
`prune-backups` property; Sentinel has no call that changes anything else); `--conductor --revoke` removes
exactly these two, `--dry-run` prints and changes nothing. Re-running the normal onboarding sets the role's
privileges back to the base list (`pveum role modify` without `--append`): run `--conductor` again after it.

The box asks `GET /access/permissions?path=/storage`, `?path=/storage/<id>` (storage) and `?path=/` (job), at
most once a minute per cluster.
