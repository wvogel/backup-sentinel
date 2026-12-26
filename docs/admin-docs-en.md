# Backup Sentinel -- Admin / Deployment Documentation

## Table of Contents

1. [Requirements](#requirements)
2. [Quick Start](#quick-start)
3. [Environment Variables](#environment-variables)
4. [OAuth2-Proxy Setup](#oauth2-proxy-setup)
5. [Cluster Onboarding](#cluster-onboarding)
6. [Appearance](#appearance)
7. [Database Management](#database-management)
8. [HTTPS / Reverse Proxy](#https--reverse-proxy)
9. [GitLab CI/CD Deployment](#gitlab-cicd-deployment)
10. [Monitoring](#monitoring)
11. [Updating](#updating)

---

## Requirements

- **Docker** >= 24.0
- **Docker Compose** v2 (the `docker compose` plugin)
- A **reverse proxy** with TLS termination (e.g. Nginx Proxy Manager, Traefik, Caddy)
- An **OIDC-capable identity provider** (Keycloak, Azure Entra ID, Google, GitHub, etc.)
- A **Valkey / Redis** instance for OAuth2-Proxy session storage (can be shared)
- Outbound HTTPS connectivity to the Proxmox PVE/PBS API endpoints

### Proxmox Compatibility Matrix

Backup Sentinel is tested against the following Proxmox versions:

| Component                   | Tested versions   | Notes                                       |
|-----------------------------|-------------------|---------------------------------------------|
| Proxmox VE (PVE)            | 8.x, 9.x          | API v2 (`/api2/json`)                       |
| Proxmox Backup Server (PBS) | 3.x, 4.x          | API v2                                      |

Earlier versions may work but are not regularly tested. If you deploy Backup Sentinel against an older version, open an issue with your results.

API tokens used by Backup Sentinel (the bootstrap scripts set them up, see [Cluster Onboarding](#cluster-onboarding)):
- On PVE: user `backup-sentinel@pve`, token `<cluster-slug>-collector` (no privilege separation), role `PVEAuditor` on `/` plus the custom role `BackupSentinelBackupList` (`Datastore.AllocateSpace`, `VM.Backup`, `VM.Config.Disk`) on `/`. PVE has no read-only way to list backup volumes: a storage's content shows a backup only with `Datastore.Allocate` on the storage, or `Datastore.AllocateSpace` plus `VM.Backup` on the VM. The custom role takes the narrower second way — it cannot change the storage configuration, but it could start or delete backups. `VM.Config.Disk` is added for the finish estimate: during a running full read Backup Sentinel reads the allocated size of the VM disks (`GET …/storage/<id>/content/<volid>`), and PVE only returns this volume info with `VM.Config.Disk` (or `Datastore.Allocate` on the storage). There is no read-only privilege for it either: `VM.Config.Disk` also allows changing a VM's disks. Backup Sentinel itself only sends read requests. To do without the privilege, take it out of the role; the estimate then works without the allocation info. For CPU, RAM and pinning (the cluster page's tooltips) the PVE sync reads `GET /nodes/<node>/status` once per online node (`Sys.Audit`, part of `PVEAuditor`) and evaluates the guest config it reads for the disks anyway; a node whose status cannot be read shows only threads and RAM from `/cluster/resources`.
- On PBS: user `backup-sentinel@pbs`, token `<cluster-slug>-collector`, roles `Audit` on `/`, `RemoteAudit` on `/remote` and `DatastoreReader` on `/datastore` for both user and token (PBS privilege separation: the effective rights are the intersection of both). All three are read-only. `Audit` covers datastores, namespaces, snapshots, usage, running tasks (garbage collection, verify) and task logs. `RemoteAudit` is needed for sync jobs that use a remote and for the remotes themselves: without it PBS lists neither, and the copies vanish from the backup diagram. `DatastoreReader` is needed for the space per guest (see "Space per guest" below). The certificate fingerprint is read from the TLS connection, not from the certificates API (that one needs `Sys.Modify`).
- PBS connection fields under Settings → Cluster: **Namespace** limits the connection to one namespace and its children (e.g. the target of a pull sync; empty = root only). **Aliases** are other host names or IPs PVE or a sync remote uses for this PBS. Backup Sentinel usually recognises a PBS itself (fingerprint, name, DNS, certificate over TLS); aliases are only needed when it cannot reach it under the other name, e.g. in a separate backup network.

---

## Quick Start

```bash
# 1. Clone the repository
git clone https://github.com/wvogel/backup-sentinel.git
cd backup-sentinel

# 2. Create configuration files
cp .env.example .env
cp oauth2-proxy.env.example oauth2-proxy.env

# 3. Edit both files with your values
#    - .env              -> database password, secret key, timezone, APP_URL
#    - oauth2-proxy.env  -> OIDC client ID/secret, issuer URL, cookie secret

# 4. Make sure the external Docker networks exist
docker network create shared-npm    2>/dev/null || true
docker network create shared-valkey 2>/dev/null || true

# 5. Start the stack (pulls the release image, nothing is built)
docker compose up -d

# 6. Verify
docker compose ps
curl -s https://backup-sentinel.example.com/healthz
```

The application's image comes ready-made from the registry: `ghcr.io/wvogel/backup-sentinel`, built with every release (see [Release images](#release-images)). To build from the checkout instead, start with `docker compose up -d --build`.

The stack consists of three containers:

| Container                | Port   | Purpose                        |
|--------------------------|--------|--------------------------------|
| `postgres`               | 5432   | Database (internal only)       |
| `backup-sentinel`        | 80     | FastAPI application            |
| `oauth2-backup-sentinel` | 4180   | OAuth2-Proxy (public-facing)   |

Your reverse proxy should forward traffic to the OAuth2-Proxy container on port **4180**.

---

## Environment Variables

### Application (`.env`)

| Variable | Default | Description |
|----------|---------|-------------|
| `APP_URL` | `https://backup-sentinel.example.com` | Public URL of the application. Used in email notifications and bootstrap scripts. |
| `DB_NAME` | `backup_reports` | PostgreSQL database name. |
| `DB_USER` | `backup_reports` | PostgreSQL user. |
| `DB_PASSWORD` | `backup_reports` | PostgreSQL password. **Change this in production** -- and change `BSENTINEL_DATABASE_URL` along with it. |
| `BSENTINEL_DATABASE_URL` | `postgresql://backup_reports:backup_reports@postgres:5432/backup_reports` | Full PostgreSQL connection string. **Not** derived from `DB_*`: if you change `DB_NAME`, `DB_USER` or `DB_PASSWORD`, set this to match. Also used for an external database. |
| `BSENTINEL_SECRET_KEY` | *(empty)* | **Required** — the app does not start without a valid key. Fernet key that encrypts the secrets in the database (PVE/PBS API tokens, enrollment secrets, restore-server credentials, SMTP password, Gotify token); it also keys the hash chain of the audit log. Keep a copy outside the server: without it the tokens cannot be read. Generate with: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `BSENTINEL_SECRET_KEY_OLD` | *(empty)* | Previous keys, comma-separated — only for changing the key. **Never just replace the key:** the stored tokens can only be read with the key they were encrypted with. To change it, put the new key into `BSENTINEL_SECRET_KEY` and the previous one here, then restart; the start re-encrypts everything with the new key, after which this line can go. If the key does not fit the stored secrets they are left untouched, the log names them (`BSENTINEL_SECRET_KEY does not fit …`), and the affected connections work again only with the right key. |
| `BSENTINEL_ADMINS` | *(empty)* | Who may do everything: e-mail addresses, user names or IdP groups, comma-separated. See [Roles](#roles). |
| `BSENTINEL_ALLOW_ANONYMOUS` | `false` | Only for running the app locally **without** a proxy. By default a request without the user OAuth2-Proxy forwards is refused with 401 (except `/healthz`, `/metrics` and the bootstrap endpoints), so the app's port gives nothing when reached past the proxy. |
| `BSENTINEL_OPERATORS` | *(empty)* | Who runs day-to-day operation (start syncs and restore tests, record tests, create interim reports). See [Roles](#roles). |
| `BACKUP_AGE_RECIPIENT` | *(empty)* | age public key (`age1…`) that `backup.sh` encrypts the database dump to. |
| `BSENTINEL_DEFAULT_TIMEZONE` | `Europe/Berlin` | Timezone for display formatting and quiet-hour calculations. |
| `BSENTINEL_SYNC_INTERVAL_MINUTES` | `60` | Interval in minutes for the automatic background sync loop. |
| `BSENTINEL_API_TIMEOUT` | `60` | Timeout in seconds for Proxmox/PBS API requests. |
| `BSENTINEL_DEBUG` | `false` | Enable debug logging (`true` / `false`). |
| `BSENTINEL_IMAGE` | `ghcr.io/wvogel/backup-sentinel` | Repository of the release image (registry/path without tag). `docker-compose.yml` starts `<repository>:latest`, `deploy.sh` pulls `<repository>:vX.Y.Z`. Change it only for a registry of your own; the server must be logged in there (`docker login`). See [Release images](#release-images). |
| `BSENTINEL_BUILD` | `false` | `true`: `deploy.sh` builds the image on the server from the checkout instead of pulling it (for a fork with changes of its own). |
| `BSENTINEL_INSECURE_SSL` | `false` | **No longer needed, not even with self-signed certificates** (see [TLS certificates of PVE and PBS](#tls-certificates-of-pve-and-pbs)). Set to `true`, a changed certificate is only reported instead of refused — meant for the switch-over; remove it afterwards. |
| `BSENTINEL_BRAND_LOGO_LIGHT_URL` | *(empty = no logo)* | Logo URL for light theme. Also shown in the weekly report header (SVG is converted to PNG and embedded; relative URLs outside `/static/` need `APP_URL`). |
| `BSENTINEL_BRAND_LOGO_DARK_URL` | *(empty = no logo)* | Logo URL for dark theme. |
| `BSENTINEL_BRAND_FONT_URL` | *(empty = system font)* | Font of the PDF report: a URL with `{weight}`, replaced by `Regular`, `Medium`, `SemiBold` and `Bold`, e.g. `https://example.com/fonts/Brand-{weight}.woff2`. The files are fetched and embedded when a report is generated; without them the report uses a system font. |
| `BSENTINEL_LOGOUT_URL` | `/oauth2/sign_out` | Logout redirect URL. |
| `FOOTER_LINKS` | *(empty)* | Footer links. Format: `Label1\|URL1,Label2\|URL2` |
| `COPYRIGHT_TEXT` | *(empty)* | Copyright text in the footer (e.g. `© 2026 Your Company`). |
| `BSENTINEL_REPORT_DIR` | `/reports` | Path for generated PDF/JSON reports. |
| `BSENTINEL_REPORT_LANGUAGE` | `de` | Server-side language (`de` or `en`) for everything generated without a browser: PDF reports, Gotify/email notifications and sync logs. The web UI follows each user's language switch instead. Any other value falls back to `de`. |
| `BSENTINEL_BACKUP_DAY_OFFSET_HOURS` | `12` | Boundary offset for the "backup day" in the sparkline. A long-running job whose last VMs finish the next morning still counts for the evening the job started. Set to `0` for wall-clock midnight. |

`BSENTINEL_DATA_DIR` (set to `/data` in the `Dockerfile`) is not read by the application; `./data` is mounted but currently unused.

### OAuth2-Proxy (`oauth2-proxy.env`)

| Variable | Default | Description |
|----------|---------|-------------|
| `OAUTH2_PROXY_PROVIDER` | `oidc` | OAuth2 provider type. Common values: `oidc`, `keycloak-oidc`, `google`, `github`. |
| `OAUTH2_PROXY_CLIENT_ID` | *(none)* | **Required.** Client ID from your identity provider. |
| `OAUTH2_PROXY_CLIENT_SECRET` | *(none)* | **Required.** Client secret from your identity provider. |
| `OAUTH2_PROXY_OIDC_ISSUER_URL` | *(none)* | **Required.** OIDC issuer URL (e.g. `https://keycloak.example.com/realms/your-realm`). |
| `OAUTH2_PROXY_REDIRECT_URL` | *(none)* | **Required.** OAuth2 callback URL: `https://<your-domain>/oauth2/callback`. |
| `OAUTH2_PROXY_COOKIE_SECRET` | *(none)* | **Required.** Random secret for session cookies. Generate with: `python -c "import secrets; print(secrets.token_hex(16))"` |
| `OAUTH2_PROXY_COOKIE_DOMAINS` | *(none)* | Your application domain (e.g. `backup-sentinel.example.com`). |
| `OAUTH2_PROXY_WHITELIST_DOMAINS` | *(none)* | Allowed redirect domains. Typically the same as `COOKIE_DOMAINS`. |
| `OAUTH2_PROXY_SESSION_STORE_TYPE` | `redis` | Session store type. Uses a shared Valkey/Redis instance. |
| `OAUTH2_PROXY_REDIS_CONNECTION_URL` | `redis://valkey:6379/0` | Redis/Valkey connection URL for session storage. |
| `OAUTH2_PROXY_SCOPE` | `openid profile email` | OIDC scopes to request. |
| `OAUTH2_PROXY_EMAIL_DOMAINS` | `*` | Allowed email domains. Use `*` to allow all. |
| `OAUTH2_PROXY_PASS_USER_HEADERS` | `true` | Pass authenticated user info as headers to the upstream. |
| `OAUTH2_PROXY_SET_XAUTHREQUEST` | `true` | Set X-Auth-Request headers. |

---

## OAuth2-Proxy Setup

Backup Sentinel delegates authentication entirely to [OAuth2-Proxy](https://oauth2-proxy.github.io/oauth2-proxy/). The proxy sits in front of the FastAPI application and handles the OIDC login flow.

### Provider Configuration

**Keycloak / Generic OIDC:**

```env
OAUTH2_PROXY_PROVIDER=oidc
OAUTH2_PROXY_OIDC_ISSUER_URL=https://keycloak.example.com/realms/your-realm
OAUTH2_PROXY_CLIENT_ID=backup-sentinel
OAUTH2_PROXY_CLIENT_SECRET=your-client-secret
OAUTH2_PROXY_REDIRECT_URL=https://backup-sentinel.example.com/oauth2/callback
```

**Azure Entra ID:**

```env
OAUTH2_PROXY_PROVIDER=oidc
OAUTH2_PROXY_OIDC_ISSUER_URL=https://login.microsoftonline.com/<tenant-id>/v2.0
OAUTH2_PROXY_CLIENT_ID=your-app-id
OAUTH2_PROXY_CLIENT_SECRET=your-client-secret
OAUTH2_PROXY_REDIRECT_URL=https://backup-sentinel.example.com/oauth2/callback
```

### Session Store

OAuth2-Proxy uses a Redis-compatible session store (Valkey) to persist sessions across container restarts. The default configuration expects a shared Valkey container accessible via the `shared-valkey` Docker network:

```env
OAUTH2_PROXY_SESSION_STORE_TYPE=redis
OAUTH2_PROXY_REDIS_CONNECTION_URL=redis://valkey:6379/0
```

### Bypassed Routes

These routes are excluded from authentication (`OAUTH2_PROXY_SKIP_AUTH_ROUTES` in `docker-compose.yml` and `oauth2-proxy.env.example`):

- `GET /healthz` and `GET /metrics` -- for monitoring (see [Monitoring](#monitoring)); restrict them at the reverse proxy if needed.
- `GET /bootstrap/proxmox-agent.sh` and `GET /bootstrap/pbs-agent.sh` -- the bootstrap scripts.
- `POST /api/bootstrap/finalize` and `POST /api/bootstrap/pbs-finalize` -- so that Proxmox nodes can call back without a session. These calls are checked against the cluster's enrollment secret instead; it is valid for 24 hours. The secrets travel in the request body, not in the URL.

### Roles

OAuth2-Proxy decides who may sign in; Backup Sentinel decides what a signed-in user may do:

| Role | May |
|------|-----|
| Viewer | See everything, download reports. Every signed-in user who is in neither list. |
| Operator (`BSENTINEL_OPERATORS`) | Also: start a sync, start, cancel and reorder restore tests, record manual restore tests, create interim reports. |
| Admin (`BSENTINEL_ADMINS`) | Everything: settings (the page itself too), add and delete clusters and PBS, change targets and intervals, delete archived reports. |

The lists hold e-mail addresses, user names or groups, comma-separated and case-insensitive, e.g. `BSENTINEL_ADMINS=it-admins,alice@example.com`. The user comes from `X-Forwarded-Email`, `X-Forwarded-User` and `X-Forwarded-Preferred-Username`, groups from `X-Forwarded-Groups` — the headers OAuth2-Proxy sets itself; `X-Auth-Request-*` headers are not read. For groups OAuth2-Proxy must receive them from the IdP (scope or `OAUTH2_PROXY_OIDC_GROUPS_CLAIM`; Entra ID sends group IDs). With **both lists empty** there are no roles and every signed-in user is admin. Every state-changing route not explicitly open to operators needs admin.

---

### Backup conductor settings

The cluster page lets admins configure the backup conductor (box *Run*, a column and selection bar in the guest table, a gear at each datastore of a registered PBS in the diagram). A cluster's `mode` is `off`, `dry_run` or `active`; a cluster becomes `active` only through its takeover (*Active operation per cluster (backups)* below), a datastore only through the takeover described in *Active operation per datastore* below, an offsite route by its own switch (*Pulling offsite routes itself* below). Saving the settings needs no extra rights on PVE or PBS (nothing is written there by it; the storage config the sync reads anyway is now kept in full) and are stored in the database: `pve_storages` (every storage of the cluster: type, content, node restriction, shared, disabled; replaced at each successful read, kept when the read fails), `conductor_cluster`, `conductor_node`, the `c_*` columns of `vm_policies`, `conductor_datastore`, `conductor_namespace`, `conductor_route` and `conductor_pbs`. Datastores, namespaces and routes are keyed by the PBS host name (`pbs_host`: the lower-cased host of the API URL), so one PBS registered by several clusters has one set of settings.

All routes are state-changing, hence admin-only (viewer and operator get 403): `POST /clusters/<slug>/conductor/{cluster,guests,apply-proposal}`, `POST /conductor/datastore`, `POST /conductor/route/<id>`. Values are validated (targets must be PBS storages of the cluster, times `HH:MM`, GC interval 1 to 30 days (the observer reads 35 days of task history; a stored larger value resolves to 30), verify re-check 1 to 365 days, retention only `keep-*` from 0 to 999, rate limit a PBS byte size such as `50MiB`; anything else is a 400), and every change is written to the audit log as `conductor.cluster`, `conductor.guests`, `conductor.apply_proposal`, `conductor.datastore` or `conductor.route`. The redirect target of the datastore and route forms (`next`) must be a path on this server; its fragment is kept only if it names a tab of the cluster page (`#overview`, `#run`), and the cluster routes redirect to the tab they belong to (`cluster` and `apply-proposal` to `#run`, `guests` to `#overview`).

The guest form posts `target` (`default`, `none` or `storage:<name>`) and `offsite` (`default`, `none` or `route:<id>`) as single choices next to `cadence`, `fleecing` and `retention_change` with the `keep-*` fields; only the fields posted are set. A single guest's form also posts `retention_offsite_change` with the fields `offsite.keep-*`: the guest's own retention of its offsite copy (`vm_policies.c_retention_offsite`, migration 53; all empty or `offsite=none`: none). The multi-selection never posts or changes it. Fleecing (`default_fleecing` of the cluster form, `node_fleecing.<node>` per node, `fleecing` per guest) must be `off`, `default` (node and guest only) or a candidate: a storage of `pve_storages` whose content has `images`, that is not of type `pbs` and not disabled (for a node: restricted to that node or unrestricted). A value that is stored right now and has left the cluster since may be posted back unchanged. The offsite routes of the pull sync jobs are stored at the end of every sync (`conductor_route`; windows, cycle and rate you edited stay), so the selects offer them without *Take over from jobs*; that button also fills the defaults that are not set yet (route, fleecing, per-node fleecing).

**Pulls per link.** Beside the limit per PBS (`pulls_per_direction`: that many pulls in and that many out), `pulls_per_link` at the target PBS applies: that many pulls at once from ONE source PBS into this PBS. Inherited PBS → app → built-in 8 (= no limit of its own). The planner counts every running pull on the link; the executor checks again before the start against Backup Sentinel's own running pulls. The limit only holds back starts, it aborts nothing. Column `conductor_pbs.pulls_per_link` (migration 45).

**Estimates by size (since v4.19.0).** How long a verify or a first sync takes is guessed from the size instead of a flat hour. *Verify:* what it reads × the datastore's pace. Counted is the newest open snapshot in full (PBS takes it first and reads it whole) and 70 seconds for each further one: PBS reads a chunk once per task, and a further snapshot takes about a minute as measured, whatever its size (since v4.63.6; before that 5 % of its size); the pace is the median of the latest ten own verifies there, a datastore without one takes the median of the others. *First sync of a group:* the newest source snapshot's size ÷ its share of the line. Every PBS has the field *Line (Mbit/s)* behind its gear (up and down alike, empty = 600); the line is symmetric, each direction counts on its own: pulls into a PBS share its download, pulls out of it its upload, the smaller end counts. A pull the other way takes nothing (since v4.20.18). For a running pull, one beside it counts only for as long as it still needs itself. What earlier first syncs into the datastore really needed of that (zeros, compression, chunks already there) goes in as a factor. *Later syncs:* the duration of the group's last pull. The field limits no speed. Guessed ends carry a "≈"; once the log gives a pace, the measured one applies. The estimate also steers the plan (a verify waits when a backup of the group would be due before it ends; a pull that no longer fits the window waits for the next). Without a size or a pace the last run's duration stays. *Running* verifies and pulls are guessed again on every look (since v4.19.2). A pull only goes on while its route's window is open: what is left of it is counted in the open hours only, an end past the window's close lands in the next window. What is done already counts: the time of every earlier run aborted at a window end (PBS keeps the chunks) and the disks its log says it is through with, by their sizes. Once a disk is through, the pull is extrapolated at its own pace: every open disk by its size at the pace of the disks already fetched (in a resumed pull only the disks really transferred count, the others pass in no time), the disk pulled now less the time spent on it (since v4.19.5). A running backup's bar takes the end measured from its PVE log, as the guest's tile does (since v4.19.7); before the log gives a pace, what it says there is to back up over the pace of the guest's earlier backups (since v4.19.9).

**Inherited run defaults.** Every value the conductor settings leave empty is inherited: guest → namespace → PBS → app defaults → built-in constant (retention); datastore → PBS → app → built-in (GC interval, verify rhythm, verify re-check age); cluster → app → built-in (start time, night end, weekly day); route → app → built-in (windows, cycle start); PBS → app → built-in (pulls per direction). The chain is implemented once, as pure functions over loaded rows (`app/services/conductor/settings.py`: `resolve_retention_sourced`, `resolve_value`, …) that return the value and its source (`guest`, `namespace`, `own`, `pbs`, `app`, `builtin`); the cluster page, the dialogs and the observer (read live every minute) all use them. The built-in constants live only there. Stored NULL means *inherit*: `conductor_cluster.start_time`, `night_end`, `weekly_day`, `conductor_datastore.gc_interval_days`, `verify_every_days` (migration 44, also on `conductor_pbs`), `verify_recheck_days`, `conductor_pbs.pulls_per_direction` and the route's `windows` and `cycle_start` are nullable; `conductor_pbs` gained `gc_interval_days`, `verify_recheck_days`, `retention_daily`, `retention_weekly` and `retention_offsite` (additive). Migration 24 sets a stored number that equals the built-in one (18:30, 07:00, Friday, 7 days, 30 days, one pull) to NULL and keeps every other number, so no effective value changes. The app defaults are `conductor.*` keys of the app settings store (`conductor.retention_daily|weekly|offsite`, `gc_interval_days`, `verify_every_days`, `verify_recheck_days`, `start_time`, `night_end`, `weekly_day`, `windows`, `cycle_start`, `pulls_per_direction`, `pulls_per_link`; JSON for the structured ones; a missing or unreadable key means the built-in constant) and are written by `POST /settings/conductor/{retention,maintenance,day,sync}` (admin only, validated like the other conductor values, one audit entry per changed key under its own key name; `reset=1` removes the group's keys). More admin-only routes: `POST /conductor/pbs` (pulls per PBS and per link 1 to 8, GC 1 to 30, verify rhythm 1 to 90, verify re-check 1 to 365, `pbs.<daily|weekly|offsite>.<keep-*>`; empty fields store NULL; audit `conductor.pbs`; the host must be a registered PBS) and `POST /conductor/retention` (the retention grids of the *Settings* tab: parallel `ns_host`, `ns_store`, `ns` and `ret.<index>.<daily|weekly|offsite>.<keep-*>`; audit `conductor.retention`). The datastore form saves its namespaces through the same function, and it may post only namespaces of its own datastore. An offsite row is stored in both `retention_daily` and `retention_weekly` of the namespace. The route form posts `inherit_windows=1` for "no windows of its own"; an empty cycle inherits.

#### What the dry run reads and stores

While a cluster or a datastore is in `dry_run` (for an active datastore the loop also acts, see *Active operation per datastore*), the conductor loop (first round 15 s after the start, then every 60 s, in the application's own process) observes and plans; without any switch in `dry_run` a round costs one query and no API call. In dry run the round only reads (GET): per physical PBS one task list (`/nodes/localhost/tasks?running=1`, all running tasks including restores and pulls) and, once an hour per connection, `/access/permissions?path=/system/tasks`; per cluster in dry run the running backups of its online nodes (the cache the cluster page shares, 20 s) and one `/cluster/tasks` for the guests' last start and stop tasks. A PBS or node that cannot be read is skipped for 5 minutes, logged once when it goes and once when it is back, and what it holds counts as unknown: nothing is planned for it. **Required read rights:** to see all tasks of a PBS the token needs `Sys.Audit` on `/system/tasks` (the `Audit` role on `/`, as for the existing reads); without it the PBS's datastores are not planned and the box says so. On PVE the existing token's read rights are enough. Everything else comes from the database the sync fills.

What it records: the table `conductor_decisions` (what would be started or aborted: time, cluster, PBS host, datastore, namespace, group, node, kind, reason key, virtual start and estimated end, abort time, source of a sync; additive, created on start). Rows are kept for 14 days (older ones are deleted by the loop). `conductor_cluster` and `conductor_datastore` got the column `dry_run_since` (when the switch went to `dry_run`; the box says *Recording since*; switches set before that fall back to the first decision on record). The box and its decisions table read only these tables and the diagram; the only thing taken from memory is what the last round could not read and which datastores were still waiting for their verify state, so after a restart that part is empty until the next minute. `GET /clusters/<slug>/conductor/run-fragment` returns the box on its own (any signed-in role, read-only, `204` while nothing is in dry run); the *Run* tab asks for it at most once a minute while it is open and visible. The start page asks one grouped query for all clusters.

Verification is counted per PBS: a snapshot copied to another PBS by a pull carries the source's verification mark, but counts as verified on the offsite side only after a verify ran there (the verify task named in the manifest must have run on that PBS's own node). Since the verification of each copy is stored by the sync (columns `finished`, `verify_state`, `verify_upid`, `encrypted`, `verify_listed` of `pbs_snapshots`; additive migrations), after the update a group gets no verify decision until the next sync of its PBS has listed its verification (the box says *verify state not read yet*). While any dry run is on, the *Backup* item in the navigation carries a small ring (`conductor-dry_run`).

#### Readiness check (read-only)

The cluster's *Readiness* tab has, at the top (admins only), the checklist *Readiness*; while the cluster is active it sits at the bottom of the tab *Operation*, is fetched there once in the background and puts a "!" on the tab when a check is not met. `GET /clusters/<slug>/conductor/readiness-fragment` returns it on its own (role `admin`, else `403`; `?fresh=1` bypasses the cache); the tab loads it when it opens, the button *Check again* asks again; as the result only exists live, the tab carries no marker for a ✗. It only reads (GET, 6 s timeout per request, no retry; a server that does not answer at all is asked once per run), stores nothing and is cached in the process per cluster and language for 60 s. Every check stands on its own: when a request fails, exactly that row is *Unknown* with the reason, never the whole list. What is read, per check (right needed in brackets):

- *For the dry run:* (1) every PBS of the diagram and of the offsite routes: `/version` with its own token (*Missing* when no registration answers); (2) all tasks readable: `/access/permissions?path=/system/tasks` per registration (`Sys.Audit` on `/system/tasks`, the `Audit` role on `/`; without it the dry run does not plan this PBS's datastores); (3) the running backups on each online node (`/nodes/<node>/tasks`, the cache the cluster page shares; a node that cannot be read counts as offline for the planner); (4) every guest has a target or *no backup* (from the database; up to 10 guests with a problem are named, then *+N*); (5) mode of the cluster and the datastores of the diagram (ready when all are in dry run); (6) whether the snapshots' verify state has been listed since the update (flag of the last observation; *Unknown* until the next sync has listed it).
- *For active operation:* (7) `/version` of PVE (at least 8.2, fleecing) and of each PBS (at least 3.4, verified-only / encrypted-only pulls); (8) `/access/permissions?path=…` of the PVE token for `VM.Backup` on `/vms`, `Sys.Modify` on `/`, `Datastore.AllocateSpace` and `Datastore.Allocate` on the PBS storages (`/storage/<id>`), `Datastore.AllocateSpace` on the fleecing storages in use; (9) `/access/permissions?path=/datastore/<store>` of the PBS token for `Datastore.Modify` and `Datastore.Verify` per datastore of the diagram, on the pulling PBS also `Datastore.Backup` on the target and `Remote.Read` on `/remote/<remote>/<source datastore>` (the namespace is not checked separately); (10) PVE `/storage`: PBS storages with `prune-backups` other than `keep-all=1`, or the legacy `maxfiles` above 0 (they make single guest backups fail once the limit is reached); (11) per offsite route, `/config/remote` of the pulling PBS (the remote exists) and the owner of the first backup group of a guest of this cluster in the target (`/admin/datastore/<store>/groups`) compared with Backup Sentinel's token: owned by the token is *Ready*, otherwise *Unknown* with the owner in the text (a fact for the stage that sets up the pull, not a defect; with no group yet it is *Unknown* too); (12) the stored job inventory: enabled PVE backup jobs, PBS sync, prune and verify jobs and GC schedules (expected today, informational only; they are disabled when switching); (13) *Foreign duties on the datastores*: from the same job inventory, per datastore in dry run or active, the enabled PBS prune and verify jobs with a schedule and the GC schedule whose comment does not contain Backup Sentinel's mark `backup-sentinel` (a job without a schedule never starts by itself and does not count). Dry run: information only; active: *Missing*. Without a datastore in dry run or active a single information row says so. Information rows do not count in the summary "N of M ready".

Rights are checked per datastore path (`/datastore/<store>`, `/remote/<remote>/<store>`, `/storage/<id>`), not per namespace: a right limited to a namespace is not seen there. `/access/permissions` gives only the propagate bit per right; a listed right counts as granted, also with value 0. The keep limit (check 10) is read per PBS storage from `GET /storage/<id>`, not from the list. The checks run in parallel (6 threads, one request at a time per server) under an overall deadline of 20 s; what is not done by then shows as *Unknown* (*timeout*), and a PBS that does not answer counts as down for the whole run (per physical host). Concurrent calls share one computation. A PBS in the diagram that is not registered in Backup Sentinel is listed once as a note and left out of every other check; the mode (5) is only a note with counts. Error texts are translated (name not resolvable, connection refused, timeout, certificate, token); the original text is in the tooltip. The verify state (6) is *Unknown* until the observation has finished a round for the cluster since the start. The rights rows name every missing right with its path. Today's bootstrap scripts grant read rights only (PVE: `PVEAuditor` plus `VM.Backup`, `Datastore.AllocateSpace`; PBS: `Audit`, `RemoteAudit`, `DatastoreReader`), so the rows for active operation show *Missing* until the rights are granted: on a PBS `pbs-bootstrap.sh --conductor <store>… --cluster-slug <slug>` adds the role `DatastoreAdmin` on the named datastores (see *Active operation per datastore*); `proxmox-bootstrap.sh --conductor` gives Backup Sentinel's PVE role `Datastore.Allocate` and `Sys.Modify` (needed for *Switch off in PVE* and for an active cluster).

#### Maintenance light per PBS (read-only)

In the diagram *Backup targets and replication* every registered PBS carries a badge (*Free*, *Busy*, *Do not interrupt*, *Unreadable*; tooltip and the dialog *Maintenance status – <PBS>*). It is built from the observation and the real plan of the conductor loop's last round, never from a new request when the page loads, is visible to every signed-in role and is absent while no cluster and no datastore is in dry run or active, or when the last round is older than 5 minutes. The open page fetches badge and dialog content again every 10 seconds (`GET /clusters/<slug>/conductor/lights-fragment`, any signed-in role, read-only, `204` without a recent round; since v4.81.1): a task that has ended disappears without a reload, with the next round at the latest (one minute). A page loaded before the first round after a restart gets its badges and dialogs the same way (`?dialogs=1` returns the whole dialog; since v4.81.3). Red: a sync (also one where another PBS pulls from this one), a GC or a restore; yellow: only a verify of one group, a prune or a backup; green: nothing runs and nothing is due within an hour; grey: the last round could not read the PBS's datastores. It does not know what the PBS's own schedules or PVE's jobs will start later. For this the round reads two more things per PBS, read-only (GET): the datastore configuration (maintenance mode) and the GC status. The PBS calls stage 2 uses are listed in `docs/conductor-pbs-api.md`. The diagram's arrows are as thick as their line is fast and carry the bandwidth inside: between two PBS the smaller of both *Line (Mbit/s)* settings, from the cluster to its near PBS (first column) 10 Gb/s, from the cluster to a PBS further away the smaller of that PBS's line and the near PBS's. Rings and bars take their colour from the share: the warning colour from 80 %, the critical one from 90 %. The cluster's box names every node with the number of its guests; a click on a node filters the table below. While a backup runs, the row of the datastore that receives is tinted and names the guest; the arrow aims at that row. A slow datastore carries a small gauge with a 1 beside its name (that many heavy tasks at a time), in the diagram and in the run view. A datastore's tooltip shows the usage of the last 30 days as a small chart (axis from 0 to the capacity, the series is PBS's own) and, where PBS expects it full soon, the forecast dotted up to that day. The dialog lists the running and the due tasks in columns: kind, place, start, how long and what stopping it costs (a short word in the colour of the light, the sentence in its tooltip). An arrow that skips a column leaves its box downward, runs below all boxes and comes up into its target (above in the same way where a box stands below). Above each arrow stands what flows there ("PVE Backup", "PBS Pull Sync" or "PBS Push Sync"), where the arrow is long enough for it. Beside PBS's estimate (from the whole month) stands Backup Sentinel's own from the last 14 days ("Full by trend"); the chart draws both, PBS's dotted, the trend dashed: it reaches to the day PBS expects the datastore full, and the trend's line says there how full it sees it in percent; a trend that is full earlier ends at the top with its own dot and day. Warnings still follow PBS's estimate. A running verify of a group counts only what it really checks: PBS counts every snapshot of the group, takes the newest first and skips the ones verified recently in no time at the very end. The run shows as a group from its first second ("0 of 5 backups verified", the first snapshot's volumes below), although PBS logs its first share only after the first snapshot. The card, the bar's end in the run view and the ring therefore say "1 of 5 backups verified" and "Skipped: 26 backups, verified already"; the end takes the first snapshot whole (PBS reads a chunk once per task, so the newest snapshot completely) and each later one at what the later ones of this task took - measured about a minute, whatever the size of the first. A verify that did not end well (failed or aborted) names its next try and the reason at the bar and in the table row ("Next try: not before 01:23", "after the night's backups", "as soon as the datastore is free" …); an abort that was not Backup Sentinel's (a PBS restart, say) is red instead of pale in the verify's colour (since v4.63.8). A group whose latest verify did not end OK keeps its turn until one ends OK: PBS marks the snapshots an aborted run got through as verified, and without this rule the rest of the group would stay open for the whole cadence and count as done (since v4.63.9). The card's volume rows have two columns: "Size" is the disk, "Data" what PBS really reads of it (empty space is a single chunk). For a volume not through yet the data figure comes from the group's last verify and is marked "≈"; share and end are counted from it. Where none is known the row shows "?", what was read so far and the latest end ("at the latest", as if the disk were full) (since v4.64.0).

While a verify of a single snapshot runs, the tooltip (on the bar in the *Run* tab, on the datastore and on the PBS symbol) lists its volumes with a bar each: verified (size, duration, pace), running (estimated share and when it will be through) or open (size and duration at the measured pace). Above them stand the total share, the pace (volume size per second and what the PBS reads from the datastore for it), the number of bad chunks and the projected end. The figures come from the PBS task log and the snapshot's file list; the running volume's share is estimated from the pace of the last volume through and marked "≈". PBS logs a volume's figures only once it is through: until then the card uses the estimate made at the start (marked as an estimate, amounts coarsely rounded) or shows a moving bar without a number - never "0 %". The ring on the datastore fills only from a measured pace. A snapshot with a single volume gets no volume list.

While a verify of a whole group (several snapshots) runs, the card counts the snapshots, like the ring: "34 of 36 snapshots verified". Within one task PBS reads every chunk only once - only the first snapshot costs its full size, each later one only what is new in it. So no share is estimated from a snapshot's size here. The card names the pace last read, the errors and the group's projected end, and lists in the PBS's order: how many snapshots were verified before, the last five with the amount really read and the duration, the snapshot being verified, and how many are still open.

### Active operation per cluster (backups)

**Opt-in per cluster; start with one cluster, datastore or route you can restore from.** A cluster an admin switches to *active* has its guests backed up by Backup Sentinel itself: one vzdump per guest to its ONE target storage, the shortest first, at most one per node and at most two per target datastore (also on one flagged slow: the operator's decision of 2026-11-29; one while a verify runs there, since v4.8.0), a failed guest retried once at the end of its node's queue, a second failure leaves it for the day (*needs attention*). Every run carries the guest's job options (mode, notes template, performance, bandwidth limit, fleecing) and `remove=0` (PVE never prunes; pruning is Backup Sentinel's on active datastores); Backup Sentinel sends no `notification-mode`, so PVE reports these runs through its own notification system like any backup. Backup Sentinel never starts two backups of one guest (planner, live re-check on PVE, database), never aborts a backup it did not start, and records each start before it sends it.

**Switching to active** (tab *Operation*, box *Active operation*, admins): the cluster must be in dry run - there is no minimum time (the operator removed the 24 h minimum on 2026-11-29); look at the dry run first. *Switch to active …* reads everything fresh and shows: the rows Backup Sentinel's backups need (PVE token rights `VM.Backup`, `Datastore.AllocateSpace`, `Datastore.Allocate`, `Sys.Modify` - run `proxmox-bootstrap.sh --conductor` first; the running backups of every node readable; one decided target per guest; the target PBS reachable and allowed to list all tasks; no keep limit on the target storages - use *Switch off in PVE* on such a storage, otherwise every backup with `remove=0` fails with "max backup limit"); the other rows of the checklist for information only; ALL enabled backup jobs of the cluster (they are switched off and remembered, nothing is deleted); the one target per guest; every (guest, storage) pair a job covers today that Backup Sentinel will drop (*dropped: second target* / *dropped: no backup*) - each must be ticked; owner warnings (a target whose PBS user does not own the guest's existing group fails the owner check); and the emergency backup jobs that will be created.

**A fleecing storage that preallocates (since v4.20.0).** PVE creates a fleecing image per disk before each backup and has about 60 s for it under the storage's lock. On a file-based storage (`dir`, `nfs`, `cifs`, `glusterfs`, `btrfs`) it is a qcow2 created with the storage's `preallocation`, `metadata` when not set: for disks of several TiB that takes longer on a NAS, and the backup aborts (`'storage-<id>'-locked command timed out`). When a cluster's settings (default, per node, per guest) use such a storage and it is not `off`, the cluster's settings warn and offer *Preallocation off*: one `PUT /storage/<id>` with exactly `preallocation=off` (and the `digest` of the read before it), only on a click, checked like switching off PVE's retention (`Datastore.Allocate` on the storage, from `proxmox-bootstrap.sh --conductor`), recorded in the audit log. Backup Sentinel reads the value from the storage list with every PVE sync.

**Emergency backup jobs**: one PVE job of Backup Sentinel's per target storage and cadence (`bs-emg-…`, comment *backup-sentinel emergency backup - do not edit*), moved forward every tick so it never fires while Backup Sentinel runs. Should Backup Sentinel stop, it fires about two hours later at night, else in the evening; then daily until the end of the month. Hourly guests are in the daily job; a guest's or node's own fleecing is not carried. Check that PVE's notifications reach you. Once all guests of a daily emergency job have their backup of the backup day from Backup Sentinel, the job's time is the next evening (start + 2 h) instead of two hours ahead. When Backup Sentinel cannot move a time (PVE refuses or does not confirm it), it says so at once: which jobs, why, when they fire - and once more when that is less than two hours away.

**Time zones:** the night window (backup day start until night end) is read in the app's time zone; the emergency jobs' schedules in the time zone of the cluster's first online node.

**Pause / Stop / Continue** for the cluster: pause starts nothing new and aborts nothing; stop aborts Backup Sentinel's running backups of the cluster and stops pushing the emergency jobs (they take over).

**Maintenance windows** (tab *Maintenance*, admins; user guide, *Maintenance windows*): table `conductor_maintenance` (migration 41), one row per window; one-time with `start_at` (UTC), weekly with `weekday` (Monday = 0) and `start_time` (local time, `BSENTINEL_DEFAULT_TIMEZONE`); *End maintenance* sets `ended_occurrence_start`/`ended_at`/`ended_by` for the current occurrence only; *Extend by* (30, 60 or 120 minutes per click, POST `/clusters/{slug}/conductor/maintenance-extend`) sets `extended_occurrence_start`/`extended_minutes`/`extended_by` (migration 42) for it alone as well, duration plus extension at most 7 days; editing a window drops both. The planner holds the cluster inside a window like a pause (`State.now` against the windows of the next two days, so in the dry run and the simulation too); the backup and pull executors check again right before each start (reason `cluster_maintenance`, *Maintenance until …: reason*; pulls: `held_by_switch`). The emergency backup jobs keep being pushed. *backup_missed* is not sent for a night a window fell into, *hourly_missed* not for a guest whose slots all lay in a window. Both are judged exactly once per cluster – the night in the first cycle after its end, the daytime window in the first after its end (`conductor_cluster.night_judged_for`/`hourly_judged_for`, migration 43): a guest that only a later settings change makes due (weekly → daily, another target, backup switched on) is no miss. Change log: `conductor.maintenance_created`/`_changed`/`_deleted`/`_ended`/`_extended` (schedule and reason); the report lists them without the reason. The tick deletes past one-time windows 90 days after their end.

**Hand back …**: the cluster goes to dry run first, running backups finish, every remembered job is switched on again exactly; a job changed or deleted since is not touched but reported, and the emergency jobs then stay. Notifications: a failed backup, a backup without result, a guest that failed twice, an emergency job not pushed for two days.

**No way back …** (since v4.18.0, only while active, with a confirmation): settles that Backup Sentinel conducts the cluster for good. From then on there is no *Hand back …* for this cluster (the route `POST /clusters/<slug>/conductor/hand-back` refuses with 409 as well), and the *Operation* tab is then called *Emergency jobs* (since v4.18.2) and shows only the *Emergency jobs* and *PVE prunes by itself* while PVE still prunes (the box *Active operation* is gone then; an open point – a guest PVE refused, a held target – is shown as *Open points* in the *Run* tab since v4.18.3, which then carries the "!") – no *Readiness* checklist and no restoring of PVE's former retention. The tab's "!" then appears only for an emergency prune job that is missing in one of the cluster's own namespaces or was not pushed for more than 2 days, for *PVE prunes by itself* and for open points of the active operation. The remembered PVE jobs are discarded (since v4.18.1; in PVE they stay switched off). The emergency backup jobs are Backup Sentinel's own from then on: a new one takes nothing from a former job, and the next run removes the `performance` the existing ones once took over and sets their `notes-template` to `{{guestname}}` (since v4.20.1; before, it was removed and the snapshots were left without a comment). It cannot be undone in the interface (columns `conductor_cluster.no_return_at`, `no_return_by`; audit event `conductor.cluster_no_return`). The switches of the datastores and routes stay as they are.

**Guests no longer in PVE (since v3.43.11):** one rule from what the PVE sync stores (`db_clusters.gone_sql`): `vms.missing_since` set (the last successful read of `/cluster/resources` did not list the vmid), its last known node not listed as offline/unknown in `nodes`, and that sync listed at least one guest. The planner, the night line, the emergency jobs and the monitoring (backup age) follow this rule; retention, verify and offsite copies of the group go on. The night line names the open and failed guests with their reason (the executor's last hold, how the last own run ended, node offline, switches, night window, "not reached yet") – from the database only.

**Cadence "every N hours" (hourly, D1–D3).** Instead of *daily* or *weekly* a guest can get the cadence *every N hours (daytime)* (guest form or *Set cadence…*; N = 1 to 12, box *also back up at night (daily)*, on by default). Stored in `vm_policies.c_cadence = 'hourly'`, `c_hourly_every`, `c_hourly_nightly`; the daytime window per cluster in `conductor_cluster.hourly_start/hourly_end` (fields *Hourly from* / *Hourly until* of the *Run* box on the *Settings* tab; empty = 07:00–19:00; start before end, no window across midnight; migration 33). The runs lie from the window start at the interval N (07:00, 09:00, … with N = 2), in wall-clock time of the app time zone (across DST changes). A guest is due at its slot while no backup of it ended since the latest slot; missed slots are not caught up – the next one counts. The hourly run is the only exception to "only in the night window": it starts inside the daytime window only. Everything else is as at night: at most one backup per node, two per target datastore, never two backups of one guest (if its nightly or another run is still open, it waits). Hourly-due guests come before daily ones, daily before weekly. With the box ticked the guest also gets its normal nightly backup; without it there is none at night.
- **Retention:** an hourly guest takes its namespace's daily retention (or its own) – it must contain `keep-hourly` ≥ 1. The form refuses *hourly* otherwise (400 with the reason), and the readiness row *Retention of the guests backed up hourly* is ✗ (it blocks switching to active). The prune after each new snapshot (active datastore) prunes with this retention.
- **What the cadence does not do:** offsite copies are not pulled hourly; the emergency backup jobs treat hourly guests as daily; monitoring expects a daily backup (`backup_policy_override = 'daily'`). The rule "no new verify on a slow datastore while the night's backups flow" is not triggered by hourly runs (a running own verify there still yields to a backup).
- **Notifications and display:** a single missed slot is not reported; if no hourly run succeeded in the whole daytime window, *hourly_missed* comes once per guest and day after the window end. Failures in the day are no attempts of the night and set no mark. The night line counts the night only; below it stands *In the day: X of Y hourly runs backed up, Z failed.* The dry run and the timeline show the hourly runs (reason *The hourly run is due*); the takeover preview lists *daily → hourly* as a cadence change.

**Needs attention.** A guest of an active cluster whose own backup failed twice as an attempt in one night (within 14 days) or whose start PVE refused tonight carries the red mark *needs attention* in the guest table until an admin acknowledges it with *Seen* in the expanded row (`POST /clusters/{slug}/conductor/guest/{vmid}/acknowledge`, admins only, in the audit log; `vm_policies.c_attention_ack_at`). Such guests are listed under *Failed* in the night line.

**Notifications of an active cluster (in addition):** *emergency_backup_ran* (one of Backup Sentinel's emergency backup jobs ran, once per run), *foreign_backup_job* (an enabled PVE backup job that is not Backup Sentinel's, in the stored job inventory after the takeover, once per job and day), *backup_target_unreachable* (a target datastore has not been observed for 15 minutes without a break in the night – its PBS does not answer or the datastore is in maintenance mode; the message names the reason and since when; once per target in 24 hours. A single answer that does not come sends nothing: the PBS is asked once more in the same cycle and every 5 minutes after that), *hourly_missed* (see above).

**Guest gone or inventory incomplete?** When a guest is missing from PVE's answer from one sync on and thereby counts as *no longer in PVE*, the message "<name> (<vmid>) is no longer in PVE – it is no longer backed up; its backups are kept" comes once. When more than 3 guests AND more than 20 % of a cluster's guests are missing in ONE sync (e.g. a narrowed token ACL or a pool the token cannot see), they do not count as gone yet (`vms.missing_unconfirmed`): the planner, the night line, the emergency jobs and monitoring keep them until the next successful sync confirms it; instead "Inventory incomplete? <n> guests are missing from PVE's answer" comes once. An own backup whose status stays unreadable is closed as lost 24 h after its start (one without UPID after 2 h) – measured from its row, so across restarts too.

### Backup on request (Back up now)

Since v4.32.0 an admin can request a backup of a single guest (the guest's details, box *Backup*, button *Back up now*; usage in the user guide). What applies:

- **Active clusters only.** The request is a row in `conductor_backup_requests` (migration 54), not a call to PVE: the planner starts the backup like any other, through the same executor, with the same live checks. A guest has at most one open request.
- **Priority, no privileges.** Requested backups come before every other backup that is due (among themselves by the time of the request). *now* skips the night window only; everything else still holds: one vzdump per node, the slots at the datastore, stop and pause (global, cluster), maintenance windows, a PBS in maintenance, a locked guest, the guest's target. A request *tonight* starts from the beginning of the night window.
- **Time limits.** *now* expires after 24 hours, *tonight* with the end of that night window. An expired or failed request is notified (*backup on request expired / failed*) and not repeated; it counts towards the guest's normal attempts only when the guest was due anyway. If the node was merely busy, the request stays open; if PVE refuses the start, it ends as failed. If the guest disappears from PVE, its open request is withdrawn without a message.
- **Protection.** With a protection (1–365 days, preset 7) Backup Sentinel sets the PBS's `protected` flag on the snapshot of this backup and removes it when the time is over – on the offsite copy through the existing rule *protection follows the source*. The guest's target datastore must be *active* for that; otherwise the dialog allows *no protection* without a comment only. If someone changes the flag by hand on the PBS, Backup Sentinel leaves it as it is and shows "protection changed by hand". While the protection of a backup that has just ended is still to be set, its group is not pruned (for 24 hours at most).
- **Comment.** At most 200 characters, one line; it is the second line of the snapshot's notes (the first stays the guest's name).
- **Audit.** Requesting, withdrawing and *End protection* are in the settings audit log (`conductor.backup_requested`, `conductor.backup_request_withdrawn`, `conductor.backup_protection_released`).

### Active operation per datastore

For a datastore an admin switches to *active*, Backup Sentinel runs prune, garbage collection (GC) and verify itself instead of the scheduled jobs; backups follow the cluster's switch (*Active operation per cluster (backups)*), pulls the route's (*Pulling offsite routes itself*). An admin's click on *Switch off in PVE* also changes one PVE setting (`prune-backups=keep-all=1` on that storage or backup job, see *PVE prunes by itself – switching it off*). This is **opt-in per datastore and off by default**; nothing changes on an installation until an admin activates a datastore, and a datastore stays in `off` or `dry_run` (read-only) as long as nobody does. The decision is recorded in [ADR-0006](adr/0006-sentinel-may-conduct-production.md). Opt-in; start with one cluster, datastore or route you can restore from, watch it, and only then switch more.

#### What Backup Sentinel does on an active datastore

- **Prune per group.** After a new snapshot of a group (whoever wrote it: a backup, a pull sync, a manual backup) Backup Sentinel prunes that one group with the retention that applies to it (guest override, else the namespace's retention for the guest's cadence, else PBS, app and built-in defaults; a guest's offsite copy follows the guest's own offsite retention, else the offsite retention of the namespace the sync writes into; *do not prune* on the namespace beats both). When several guests claim one group (the same VM ID from two clusters in one namespace), it is no longer left out since v4.31.0 but pruned by `observer.strictest`: per keep option the smaller value, over the options every rule has; without a common option the rule with the smallest sum. A rule that cannot be resolved still gives no retention (fail closed). The duplicate is a note in the tab *Readiness* (`shared_group`) and a warning sign in the guest table. It waits while a GC runs on the datastore or the group is being backed up, synced, verified or restored; at most 20 groups per datastore and cycle.
- **GC by interval.** Every GC interval (default 7 days, 1 to 30), and only when nothing else heavy runs on the datastore and no prune runs. It waits while an interrupted pull into the datastore is still due, at most 14 days (see *Pulling offsite routes itself*). A running GC is **never aborted**, not by stop, not by hand back, not by maintenance (all of its progress would be lost). **GC now** (since v4.33.0, box *Garbage collection* in the datastore's dialog, admins only, active datastores only): `POST /conductor/datastore/gc-now` writes the moment into `conductor_datastore.gc_requested_at` (migration 55), `POST /conductor/datastore/gc-now/withdraw` clears it; both are in the audit log as `conductor.gc_now`. The request is open until a GC ended successfully after it, at most 24 hours (`app/services/conductor/gc_request.py`; nothing is cleaned up, an old moment simply no longer counts). The observer hands it to the planner as `Datastore.gc_requested_at`; there it replaces only the condition "interval has passed" – every other rule (idle datastore, no prune, interrupted pull, back-off after a failed GC, stop, pause, PBS maintenance) stays, and a due GC goes before a new verify as always. `planner.gc_hold` names why it does not start in this cycle; the box shows it from the last cycle. The route refuses with 409 when the datastore is not active or a GC runs there.
- **Verify per group, one at a time.** One verify task per backup group, one per datastore at a time (never together with a GC), snapshots never verified and those verified longer ago than the re-check age (default 30 days). On a datastore flagged *slow* a verify starts only when nothing else heavy runs there – except one pull (into it or out of it), beside which it starts since v4.16.0 – with one read thread. Since v4.27.0 *Verify: read threads* in the datastore's window sets the number (PBS parameter `read-threads`, 1 to 32) and goes before the slow datastore's one thread; empty and not slow, Backup Sentinel sends nothing and the PBS's own setting applies. The parameter goes only to a PBS from 4.1 on (version read per PBS and kept for an hour; unreadable = send nothing): an older one would refuse it and the verify would not start at all.
- **New snapshots every N days, planned anew every day (since v4.8.0).** PBS reads a chunk once per task, so one verify over the five snapshots of five days reads far less than five daily verifies. A group with snapshots never verified gets its verify when its last verified snapshot is *Verify new snapshots every … days* old (default 5, 1 to 90; datastore → PBS → app → built-in, `verify_every_days`; half a day of slack, so the rhythm does not drift a day; a group without any verified snapshot and a snapshot whose verify failed or is due for the re-check are due at once). The groups thereby spread over the days by themselves. Each day Backup Sentinel decides again what is sensible: no new verify on a datastore while a cluster backing up into it is in its night window and still has guests due there (every datastore, not only slow ones); once the night's backups are through, the due group with the **longest** expected verify starts first (its last successful verify duration, one hour without one), then the others, longest first, but only those expected to end before the next night's backups start. The day's first verify starts even when it is not expected to fit. **Backup Sentinel never aborts a verify for a backup:** a verify that takes longer than expected runs on beside the backups, over two days if need be, and nothing new starts on that datastore until it is through. While a verify runs on a *slow* datastore it takes **one** backup writer instead of two (planner and the executor's live check alike). Consequence for offsite routes: a pull copies only verified snapshots, so an offsite copy can be up to N days older than the newest backup. Since v4.26.4 a verify that takes longer than a whole backup day does not wait for that first place: it starts when its turn has come and runs beside the backups if need be. The same holds for a group whose last verify failed and that has a newer backup not verified yet (it does not wait for the cadence either).
- **A verify waits for a write of its group that is about to come.** PBS reads a chunk once per task, so a verify that starts at 17:24, runs nearly five hours and misses the snapshot the 18:30 backup writes is followed by a second verify reading nearly the same data. Backup Sentinel therefore holds the verify of a group (other groups take the slot) while the group's write is pending right now or would start before the verify ended: on a backup namespace the guest's own backup (a guest of a cluster in *active* or – in the dry run – *dry run*), on an offsite namespace the route's pull (a source snapshot not pulled yet, or the source's backup of tonight: backup → pull). The verify's expected run is the group's last successful verify duration (from the task history, own tasks included; one hour without one) plus 30 minutes, at most 8 hours. No wait for an hourly guest, a guest gone, excluded or needing attention, a node offline or in maintenance, a backup or pull in its back-off after a failure, a route that is off, a cluster or route not conducted, paused, stopped or in a maintenance window (now or when the night starts). A pending write holds the verify at most until the night window ends and at most 12 hours after the backup day started (a pull: 12 hours after the end of the snapshot to copy); then it runs anyway. After the write the usual rules apply (not while it is written, not before the listing shows the new snapshot), and one verify takes the old and the new snapshot (on an offsite namespace a task over the whole group). The rule is derived from the database every minute (no memory: it survives a restart) and holds alike in dry run and the simulator. The Run tab says *Verify of vm/… on … waits for tonight's backup* (or *… for the offsite pull*).
- **The guest's name is in every snapshot's comment (since v4.20.1).** Backup Sentinel's backup run always carries a `notes-template`: the taken-over PVE job's, else `{{guestname}}` – also without a remembered job (after *No way back*, with a new target) and in the emergency jobs. A finished snapshot without a comment in a guest's backup target or offsite copy gets that guest's name: only on datastores in active operation, never under a stop, a pause or a PBS's maintenance, newest first, at most 20 per datastore and cycle. Before every write Backup Sentinel reads the notes afresh; an existing comment is never replaced. A group two guests claim and a guest without a name are left alone. It is no task and does not show in the Run tab; one log line per write (`conductor write: set notes …`). Right needed: as for protecting (`Datastore.Modify`, or `Datastore.Backup` as the owner); a 403 rests the datastore for an hour.
- **Protection of an offsite copy follows its source (since v3.42.0).** A sync does not carry PBS's `protected` flag. For every guest with an offsite target, a snapshot that is protected on the backup target and whose copy (same group, same backup time) exists unprotected on the offsite namespace gets protected there by Backup Sentinel; the offsite datastore's switch decides (dry run records *would protect*, active does it; at most 20 per datastore and cycle). Backup Sentinel removes a protection only if it set it itself, the source snapshot still exists and is no longer protected; a protection a human set is never touched, and a copy whose source snapshot is gone stays protected. A protected source snapshot that has **no** offsite copy (the weekly sync transfers only the newest verified snapshot) is not fetched – Backup Sentinel will **not** fetch it; transfer it by hand if an offsite copy is wanted. The readiness box lists such snapshots per offsite group (count, newest), and one notification is sent per group and newest snapshot. A protection on a copy whose source is protected belongs to Backup Sentinel: when the protection at the source is lifted, Backup Sentinel lifts it on the copy, provided Backup Sentinel set it. To keep a copy for good, leave the source protected or protect the copy BEFORE the source is protected. Backup Sentinel records the source of every protection it sets; when a guest moves to another datastore it does not lift the protection (the copy stays protected). Before every write it reads the current flag: a copy protected already is left alone, and a protection is lifted only while the source is unprotected right now. An offsite group that guests from different source groups are copied into is not managed (a note in the readiness box). A protection whose setting got no answer stays and is shown as a note; lift it by hand if needed.
- All tasks Backup Sentinel starts run under the connection's token (its name shows in the PBS task list), and every switch is in the change log. Backup Sentinel records each of its own tasks (table `conductor_tasks`) and keeps that record for 90 days; its protect/unprotect records are kept for good (they say which protections are Backup Sentinel's).

#### What Backup Sentinel never does

- The datastore's switch starts **no backup and no sync**: backups follow the cluster's switch (*Active operation per cluster (backups)*), pulls the route's switch (*Pulling offsite routes itself*). Backups and syncs keep coming from the existing PVE and PBS jobs; the planner sees them as running tasks and plans around them.
- It never deletes a snapshot or a group by name. Snapshots disappear only through PBS's own prune call with a retention; the retention is never harsher than the resolved one, and PBS itself never prunes a protected snapshot.
- It never aborts a GC, and never aborts a task it did not start (a backup, a sync, a foreign verify, a restore): only its own verify, and that only on *Stop*, at hand back and on a slow datastore for a pull whose window would otherwise pass – never for a backup.
- It never changes a job that is not marked as its own, with one exception: at takeover and hand back it disables and restores the datastore's prune jobs, verify jobs and GC schedule, and on an active datastore a foreign prune, verify or sync job that is off is deleted (see *No dead jobs* below). The datastore's switch never touches sync jobs; only a route's takeover does. The jobs Backup Sentinel creates (the emergency prune jobs) carry the mark `backup-sentinel` in their comment and an id starting with `bs-`.
- The datastore's switch does nothing on PVE (Backup Sentinel writes to PVE only for an active cluster and for the button *Switch off in PVE*, see *PVE prunes by itself – switching it off*) and nothing on a datastore that is not `active`.

#### What you must do first

1. **Run the datastore in dry run** and look at the box *Dry run* (what would be started, and why) before switching. There is no minimum time: the operator removed the 24 h minimum on 2026-11-29.
2. **Give the token the role `DatastoreAdmin`** on the datastore. PBS has only built-in roles, and `Datastore.Modify` (needed for prune and GC) exists only in `DatastoreAdmin`. Run the bootstrap script once more on the PBS, in conductor mode (it uses the existing user `backup-sentinel@pbs` and the token `<cluster-slug>-collector`; nothing is registered again):

```bash
# look first: prints the ACL lines it would add or find, changes nothing
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/pbs-agent.sh) \
  --conductor nas-a nas-b --cluster-slug pve-berlin --dry-run

# then grant
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/pbs-agent.sh) \
  --conductor nas-a nas-b --cluster-slug pve-berlin
```

   The mode gives the user **and** the token (a token's rights are the intersection with its user's) the role `DatastoreAdmin` on `/datastore/<store>` for exactly the datastores named, never on `/` or `/datastore`. It is idempotent, prints each ACL line as *added* or *present* and ends with a warning: **this role could also delete snapshots and groups; Backup Sentinel has no call that does.** `--revoke` removes exactly those lines again (`--conductor nas-a --cluster-slug pve-berlin --revoke`); `--dry-run` works with both. The normal onboarding arguments are not needed in this mode and nothing is sent to Backup Sentinel. For an active cluster and the button *Switch off in PVE*, `proxmox-bootstrap.sh --conductor` grants the PVE rights needed (see *Active operation per cluster (backups)*).
3. **Go through the checklist** in the takeover box (next section). Everything that blocks is named with what to do.

#### Takeover, step by step

In the diagram *Backup targets and replication* the gear at the datastore opens *Run – <PBS> / <datastore>*. The fieldset *Active operation* shows *Dry run since …* and the button *Switch to active …*, which opens the confirm box:

1. **Checklist** (each row ✓, ✗ or ?; any ✗ or ? blocks, except a confirmable stricter retention): the PBS answers; version 3.4 or newer; Backup Sentinel may list all tasks; the token has `Datastore.Modify` and `Datastore.Verify` on the datastore and `Sys.Audit` on `/system/tasks` (the row names the role and repeats the warning); the datastore is not in maintenance mode; the datastore is in dry run; the job inventory; and per namespace the retention comparison; one row per PVE storage or backup job that prunes into the datastore by itself (confirmable). The namespace list is read live; if it cannot be read the takeover is refused. The PVE rows come from the last PVE sync (up to an hour old): a PVE rule added since is not in the checklist, but the warning box *PVE prunes by itself* and the drift guard report it after the next sync. All reads of the checklist share one deadline (20 s); a row not read in time is *unknown* and blocks.
2. **What is switched off**, listed per job with namespace, depth, retention and schedule: every enabled prune job and every verify job with a schedule, and the GC schedule of the datastore. Jobs already off are not remembered. A verify job and the GC schedule are switched off by removing their schedule, a prune job by `disable`.
3. **Before each write the original is remembered** (table `conductor_takeover`, in the database), then the job is changed with the PBS's digest, so a change made in between is refused instead of overwritten. If the PBS refuses one write, the takeover stops there: the mode stays as it was, what was disabled so far stays remembered and can be handed back.
4. **Retention is adopted** from the prune jobs that are being replaced (next section), then the datastore becomes `active`, the emergency prune jobs are created and the change log gets one entry (`conductor.activate`: disabled, adopted, confirmed).

The button is greyed while anything blocks. After the switch the *drift guard* watches the datastore: an enabled prune or verify job or GC schedule without Backup Sentinel's mark counts as a foreign duty and the readiness row *Foreign duties on the datastores* turns *Missing*, because it and Backup Sentinel would both work.

**Retention at takeover.** Today's jobs know one retention for all guests, Backup Sentinel one per namespace and cadence, so the takeover compares them per namespace:

- A prune job covers the namespaces its `ns` and `max-depth` say; a job without `ns` covers every namespace of its datastore. Where Backup Sentinel has no setting of its own, the job's keep values are adopted for **both cadences** (daily and weekly rows), and with several jobs on one namespace the most generous value per keep option wins.
- A prune job without any `keep` option, or a namespace no job covers, is adopted as **do not prune** (a checkbox per namespace in the retention grid; it resolves to no retention, never to a default, and beats a guest's own retention).
- Where Backup Sentinel already has a setting that is not shown to keep at least what today's job keeps (or would prune where no job prunes), the row is ✗ *stricter than today's job* and the takeover is refused unless you tick the explicit confirmation for exactly that namespace in the confirm box (audited). Guest overrides are counted and the stricter ones named, not compared. *At least what today's job keeps* means: the same keep options with every value at least as high, or a simulation on a regular history (one backup a day and one a week, every day of eleven years; with `keep-last` or `keep-hourly` in play also two to three a day over four months) finds no snapshot today's job keeps that Backup Sentinel would delete. PBS's prune is not monotone: a higher value or one more option does **not** guarantee keeping more (a snapshot one option removes is skipped by the later ones; `keep-monthly 5` plus `keep-weekly 1` can delete the only snapshot of a month that `keep-monthly 5` alone keeps). The same check applies to an adopted retention merged from several jobs or from a pull root and its sub-namespaces: if the merge could delete more than one of its sources, the row needs the explicit confirmation too. The simulation is an estimate: it assumes daily runs in a fixed order, a real history can differ.
- A sub-namespace of a pull root (offsite copies, no guest backs up into it) follows the offsite retention of that root: it is compared against it, and the root adopts the most generous value over itself and its sub-namespaces.

#### No dead jobs (since v4.25.0)

A job PBS never starts by itself any more only shows its last run there - old or failed. On an active datastore Backup Sentinel therefore deletes every foreign prune job that is disabled or has no schedule and every foreign verify job without a schedule; where an active route pulls into the datastore, also every foreign pull sync job without a schedule. This happens right after the takeover and, for datastores that are active already, while running (at most one query per datastore and hour, not under a global stop). A job with a schedule that is switched on is never deleted: the writer reads it again right before and sends the digest.

- A job the takeover switched off and remembered stays remembered (marker `deleted` in `conductor_takeover` or `conductor_route_jobs`); *Hand back …* creates it again exactly as it was.
- A job that was off before is not remembered and not created again; its configuration is in the audit log (`conductor.jobs_tidied`).
- One verify job of Backup Sentinel's own without a schedule stays per datastore (id `bs-vfy-…`, comment `backup-sentinel: verify on this datastore is run by Backup Sentinel …`): it never runs and only says who verifies here. For prune the emergency prune jobs say so, for sync the route's emergency sync job. *Hand back …* removes it.
- Backup Sentinel's own pull slot jobs (`bs-pull-…`) are deleted once they have been idle for 30 minutes; the next pull creates its slot job again. Outside the pulls the PBS then lists only the emergency jobs and the verify note.
- When PBS refuses a delete, the job stays switched off and remembered as before v4.25.0; the next round tries again.

#### Handing back

*Hand back …* in the same fieldset: the datastore goes to `dry_run` first (nothing new starts), Backup Sentinel's own running verifies are aborted (never a GC), then everything remembered is restored in reverse order: prune jobs enabled again, verify schedules and the GC schedule set again, and the emergency prune jobs removed. A job that is gone on the PBS is reported as such; a job whose configuration was **changed on the PBS meanwhile** is not touched, stays off and is reported loudly (a notice that stays until you close it, and the datastore dialog lists the item as still switched off; a failed hand back's notice stays as well); after checking it, *Mark as done* closes the item. The emergency prune job stays, and keeps being pushed (not under a global stop), while a remembered job of the hand back is still open. Once only the removal of the emergency prune jobs is left and it fails, Backup Sentinel retries it every 15 minutes and no longer pushes them meanwhile: they then fire at most 7 days after their last push (on purpose). A hand back that failed half-way can be repeated.

#### The emergency prune job (dead-man's switch)

If Backup Sentinel is gone, nothing would prune. For every active datastore Backup Sentinel therefore keeps **one prune job per namespace** (depth 0, only that namespace; id starting with `bs-emg-`, comment starting with the mark) with the **most generous retention in force there** (per keep option the maximum over the namespace's default and every guest's resolved retention). Because PBS's prune is not monotone, that maximum is checked against each group's own retention the way the job really fires: once, on what the group's own rule left, after about 8 days of backups in which nothing pruned. The job must keep everything the group's rule would keep then (applied once, or by its own daily pruning over those days); identical retentions are always safe, anything else is simulated (more options or higher values alone are not enough). Where it could delete more than a group's own rule, the namespace gets **no** job (*mixed retention*). Its schedule is a single date at 03:00 PBS time, the first 03:00 at least 7 days after Backup Sentinel's last sign of life, and Backup Sentinel moves it forward once a day while it lives (it is changed, never recreated). **If Backup Sentinel stays away, the job fires once, 7 days after its last sign of life, not daily** (a calendar expression "from a date, then daily" does not exist); the PBS's timezone is read once a day (`GET /nodes/localhost/time`), without it the app's timezone is used. It is not pushed under a global stop (see below) and is pushed under pause and PBS maintenance. A namespace gets **no** job where it is set to *do not prune*, where a group in it has no certain retention (a guest without a backup target, conflicting claims, an invalid retention) or where the inputs cannot be read; an existing job is then deleted. The readiness box lists these namespaces (*No emergency prune for …*), because if Backup Sentinel dies nothing prunes there. A namespace whose job is wanted but absent on the PBS (by the stored job configuration: it could not be created, or it was deleted by hand) is a ✗ row *Emergency job missing: …*; the next push creates it again. When the job cannot be created at the takeover, the notice says it is left to the next run. A job that has not been pushed for more than 2 days is flagged ✗ and notified; a run of a prune job while only Backup Sentinel's emergency jobs are enabled is notified once.

#### PVE prunes by itself – switching it off

PVE deletes old backups on the PBS after every backup when the PBS storage or the backup job carries a retention of its own (`prune-backups`); the box *PVE prunes by itself* on the *Readiness* tab (the tab *Operation* while the cluster is active) shows it (in every mode; the tab then carries a “!”). Each card has the button **Switch off in PVE** for admins. It opens a confirm box with the simulated numbers per namespace and cadence: *today (all rules)* and *afterwards (without this PVE rule)*, in the sentence "afterwards only this applies: <rules> – N backups stay instead of M (back to …)". It warns when **more** stay afterwards (more space on the PBS) or when **no rule** prunes there afterwards (nothing is deleted until another rule applies). Backup Sentinel's retention counts only on an *active* datastore; in dry run Backup Sentinel does not prune yet. All these numbers, in the box and in the confirm box, are an **estimate**: a regular history (one backup a day or a week) with every rule pruning once a day in a fixed order; irregular backups, another order or a rule that prunes less often can change the result. Filling the box needs no extra right: the sync reads each storage's retention from the storage list (`GET /storage`, `Datastore.Audit` is enough); only the button reads the single storage (`GET /storage/<id>`, needs `Datastore.Allocate`). A storage whose retention is not known gets no card; it is named in one muted line under the cards and counts neither on the start page nor at the tab.

This is **Backup Sentinel's only write to PVE** in this stage: `PUT /storage/<id>` (a storage of type `pbs` only) or `PUT /cluster/backup/<id>`, with exactly one parameter, `prune-backups=keep-all=1` ("Keep all"). Backup Sentinel sets the value explicitly instead of deleting it: a job without its own value takes the storage's. First Backup Sentinel reads the object, remembers the old value (a takeover row `pve_retention` per cluster and object) and sends the storage's `digest` along (PVE refuses if someone changed it meanwhile; a backup job has none in PVE). Afterwards Backup Sentinel reads the value back and stores it at once, so the box does not go on warning until the next sync. Every write is in the audit log (old → new). If PVE does not answer, the outcome is *unknown*; the next PVE sync shows what holds.

Then the card says "switched off in PVE on … by …" with **Restore PVE's retention**: it puts the remembered value back (or deletes the property where there was none), but only while `keep-all=1` is still there – Backup Sentinel does not overwrite a change made by hand. If someone switches the retention on again in PVE, the box warns again after the next sync, the card says "was switched on again in PVE (switched off by Backup Sentinel on …)" and offers the button again; when Backup Sentinel switches it off again, the remembered value is replaced by the one PVE shows just before that write (the value a human set last), so a restore brings that one back; switching off an object that still shows Backup Sentinel's `keep-all=1` never overwrites it. When a datastore is *handed back*, the dialog lists these rows of the clusters backing up into it with **Restore PVE's retention** – offered, never automatic.

Rights: `proxmox-bootstrap.sh --conductor` (on a PVE node, as root) adds exactly `Datastore.Allocate` and `Sys.Modify` to Backup Sentinel's role `BackupSentinelBackupList` and prints each as *added* or *present*; `--revoke` removes exactly these two, `--dry-run` changes nothing. As the role sits on `/`, they apply to every storage and job - plainly: `Datastore.Allocate` on `/` could create, change and delete any storage, `Sys.Modify` on `/` could change the nodes' network, DNS, time and repositories and the cluster options. Backup Sentinel has exactly two calls that use these rights (`PUT /storage/<id>` and `PUT /cluster/backup/<id>`, each with `prune-backups` only), and neither does any of that. A job write also needs `Datastore.Allocate` on the job's storage (PVE checks it for a non-root user); an older job from `vzdump.cron` is not changed (PVE would rewrite it into `jobs.cfg`) - change that one in PVE yourself. Nor is a storage or a backup job that still carries the legacy `maxfiles` (alone or next to `prune-backups`): its button is greyed out where the stored data shows it, and the click is refused with the same reason where only PVE's own read shows it (*legacy maxfiles setting – change it in PVE by hand*); set *Keep all* in its retention in PVE, which replaces `maxfiles`. Running the normal onboarding again resets the role to its base privileges: run `--conductor` again afterwards. While a right is missing (`GET /access/permissions?path=/storage`, `/storage/<id>`, `/`, asked at most once a minute) or cannot be read, the button is greyed out and names the reason and the command. The API facts are in `docs/conductor-pve-api.md`.

#### Pause, stop, continue, PBS maintenance

All of these are for admins and are audited (`conductor.switch`, old → new).

- **Pause** (global; 15 to 1440 minutes, then it ends by itself): nothing new starts, what runs finishes, the emergency prune jobs keep being pushed. *Continue* ends it earlier. A pause is refused while a stop is set.
- **Stop** (global, no time limit): nothing new starts, Backup Sentinel's own running verifies are aborted, **a running GC is not**, and Backup Sentinel no longer pushes the emergency prune jobs, so they take over after their time (an emergency job a hand-back could not remove is still removed: that only takes back what Backup Sentinel made). It stays so until *Continue*; stopping again changes nothing.
- **Continue** ends pause or stop.
- **Prepare for maintenance** (per PBS, default 120 minutes, 15 to 1440): nothing new starts on that PBS, neither as source nor as target of a sync; what runs finishes; the emergency jobs stay pushed; the light's dialog says when the PBS is probably free. *Continue* there ends it earlier.

Pause and stop exist globally and per cluster (since v3.43.0); globally they hold the duties of every active datastore, per cluster the backups and pulls of its guests. Where: the status line with *Pause …*, *Stop …* and *Continue* sits at the top of the *Run* tab of every cluster that is itself in dry run or has a datastore in dry run or active, on the start page above the cluster cards while a switch is set or any datastore is active, and at the top of *Settings → Run*. Viewers and operators see the status only. *Prepare for maintenance* is in the dialog of the maintenance light at the PBS box. The *Backup* item in the navigation carries a marker while Backup Sentinel is working, paused or stopped, or a dry run is on.

#### What is not pruned

Backup Sentinel does not prune the backups of a guest without a backup target (no backup, template, target unknown) in the namespaces its cluster backs up into and their offsite copies; old groups in a namespace no cluster writes into any more count as foreign and keep that namespace's daily retention. A group is also not pruned while its retention is not certain (conflicting claims, an invalid retention, inputs that could not be read this round): the rule fails closed. A namespace without a retention of its own is pruned by the default of the chain (PBS, app, built-in: 30 daily and 6 monthly, weekly guests 5 weekly and 6 monthly, offsite the last 4) – since v4.18.0 on an active datastore too; before, nothing was pruned there without values of its own. In the *Settings* tab's retention block each namespace says how many of its groups are not pruned for this reason (*N groups are not pruned (guests without a backup target)*, from the stored listing, no PBS call); nothing is shown when there are none.

#### Verify on sync targets

On a datastore a sync writes into (an offsite target), the pulled copy's manifest carries the **source's** verification state, and PBS's `ignore-verified` filter would skip a copy that was never verified there. Backup Sentinel therefore always sends `ignore-verified=false` there, for the one snapshot not verified on this PBS or, when several are open, for the whole group in one task (shared chunks are then read once). Whether a copy counts as verified on a PBS depends on the verify task having run on that PBS's own node. A successful verify after which the PBS still shows no snapshot verified by it is logged as a provenance mismatch, notified, and that group is held back for 24 hours.

#### Notifications

Through the existing notification channels (each deduplicated): a failed GC started by Backup Sentinel; a corrupt snapshot an own verify found, else an own verify task that ended with an error (together exactly one notification per failed verify: when it settles the task Backup Sentinel reads the group's snapshot list once and says *corrupt* when PBS flags a snapshot failed by exactly this task); a verify without effect (provenance mismatch); a GC overdue (more than twice its interval ago); an emergency prune job that ran; an emergency prune job not pushed for more than 2 days; protected source snapshots without an offsite copy (once per offsite group and newest snapshot). A permission error (HTTP 403) holds that kind of task on that datastore for an hour and resets the readiness cache. When an own task ends with an error (or warnings), Backup Sentinel reads its task log once (`GET /nodes/localhost/tasks/{upid}/log`, the last 2000 lines, 5 s, no retry; for a PVE backup the log it reads anyway) and keeps an excerpt with the task (`conductor_tasks.log_excerpt`, at most 60 lines / 8 KB; it lives as long as the row, 90 days). An unreadable log leaves the excerpt empty (logged at INFO); the task is settled all the same. After a failed verify Backup Sentinel also keeps the group's backup times as PBS lists them right after it (`group_snapshots`) and starts no verify of that group until a snapshot came or went or one was verified after it (also across a restart). *Whole log* in the tab *Run* (admins only) reads the last 2000 lines live through the connection that started the task (the rights of the status read: `Sys.Audit` on `/system/tasks`).

### Pulling offsite routes itself

An offsite route (source datastore/namespace → offsite datastore/namespace) has a switch of its own, **Off → Dry-Run → Active**, in the datastore's window (gear in the diagram) under each route, box *Backup Sentinel pulls this route*. The form knows only *Off* and *Dry-Run*; *Active* is reached only through the checked takeover *Switch to active …* (from Dry-Run; there is no minimum time – looking at the Dry-Run first is advisable) and left only through *Hand back …*. Every change is in the audit log (old → new).

#### What an active route does

- Backup Sentinel pulls each guest group of the route **once per cycle** (the route's weekly cycle setting, however often the guest is backed up) inside the windows: the newest verified and encrypted snapshot. A pull that ended well but copied nothing (its log: "no new data to pull", e.g. started between a backup and its verify) counts for the cycle only until a source snapshot becomes pullable after it; then the pull is owed again. If it is offsite already, nothing is pulled. A successful run of a sync job Backup Sentinel did not start counts as the cycle's pull only for the groups whose guest backs up into the datastore that job pulls from (two routes may copy into one namespace from different datastores). A run whose source is not known (stored before v4.0, or its job is gone) does not count in a namespace with several sources. The *Run* tab says per active route, in one short line, how many pulls of this cycle are still owed and why they are not running right now; a group already pulled in this cycle does not count (its copy ages until the next cycle – the normal state).
- Every pull is a run of a sync job of Backup Sentinel's own **without schedule** (`bs-pull-…`, comment with Backup Sentinel's mark, one per slot), set to exactly that group right before: `group-filter=group:<group>`, namespaces, bandwidth, `transfer-last=1`, `max-depth=0`, `remove-vanished=0`, `verified-only`/`encrypted-only` as the taken-over job had them. `POST /pull` is not used (it would make the caller the owner and cannot be attributed).
- **Owners stay as they are.** The job runs as exactly the owner the group has offsite (read fresh per group – owners are mixed within one namespace); a new group gets the taken-over job's owner (none given: `root@pam`). Backup Sentinel never changes a group's owner.
- Never two pulls of one group, never a pull beside a sync into the same namespace (or above it) – also not beside a manual "Run now"; at most *pulls per direction* into and out of a PBS; on a slow datastore not beside a backup, and beside a running verify exactly one pull (since v4.16.0; until then none: a verify of a large group, running for days, held every pull back), never into the group being verified.
- At window end and on *Stop* (global or the cluster's) Backup Sentinel aborts its **own** pulls; *Pause* lets them finish. A pull Backup Sentinel did not start is never aborted. An aborted pull can leave a snapshot directory without a manifest at the target; PBS lists it as unfinished. In a namespace a pull writes into, a snapshot listed unfinished is never a copy (no verify, no protection, not *current*) until a listing shows it finished – the next pull fetches it completely.
- **An interrupted pull is resumed first.** A group whose latest own pull Backup Sentinel aborted at the window end, with none completed since, keeps the chunks already transferred – the next pull skips them – so it goes first in the next window (several: the one waiting longest first) and gets the whole window. While such a pull into a datastore is still due, that datastore's GC waits (a GC would delete the transferred chunks), for at most 14 days from the first abort; and on a slow target datastore the verify of the pull's own group does not start if it would still run when the route's next window opens (without a duration estimate: not at all; since v4.16.0 only that group – verifies of other groups run, one pull goes beside a verify). A running verify is never aborted for it. The *Run* tab names both holds. What an aborted or failed pull left behind (an unfinished snapshot) is no copy: the pull stays owed and PBS takes the snapshot up again (`re-sync snapshot`). **A pull that was begun is finished with the same snapshot (since v4.24.0).** A PBS sync job cannot be told which snapshot to copy: with `transfer-last=1` and `verified-only` it takes the newest verified one, and a snapshot it has not copied before it fetches whole – it skips only the volumes of that very snapshot that are complete at the target. So while the unfinished snapshot of a pull lies at the target (newer than every finished copy, still at the source, at most 14 days old, route active or in dry run), the group is **not verified at the source** as long as that snapshot is the newest verified one there (a verify would mark a newer one, and the next pull would begin that one from its first volume), and the group is **pruned neither at the source nor at the target**, whatever its retention says. The *Run* tab names the waiting verifies. Where someone else verifies a newer snapshot at the source, Backup Sentinel cannot prevent the switch. What every ended own pull fetched is read once from its task log (table `conductor_tasks`, column `pull_fetched`); a resumed pull's pace comes from it. In the same way Backup Sentinel reads once, after each own GC that ended successfully, what it freed (columns `gc_removed_bytes` and `gc_pending_bytes`, migration 56): the exact counts from the datastore's GC status (`GET /admin/datastore/{store}/gc`) while that is still this run's, else the lines *Removed garbage* and *Pending removals* at the end of the task log (rounded as PBS writes them). GCs of the last 35 days without a number are filled in the same way (3 per round, 5 s, no retry); where nothing is readable the number stays empty (logged at INFO) and is not asked again before the next restart.
- A pull whose outcome Backup Sentinel does not learn (timeout) is recorded as *outcome unknown* and not repeated blindly; the next tick recognises the running task. A failed pull waits with a growing delay (back-off) and is notified once; a guest whose newest pullable snapshot has not been offsite for more than a cycle is notified as overdue.

#### The takeover and the checklist

The checklist reads fresh: the offsite PBS (reachable, **PBS 4.1 or newer** – only there `verified-only`/`encrypted-only` apply before `transfer-last` –, all tasks readable), the token's rights (`Datastore.Backup`, `Datastore.Modify`, `Datastore.Audit` on the offsite datastore, `Remote.Read` on `/remote/<remote>/<source store>`), the owners of the offsite groups (✗ where a pull would fail PBS's owner check; groups whose owner differs from today's job are named – they fail today too), the remote, the source datastore, the Dry-Run (no minimum time), the sync jobs (✗ for a job that overlaps the route and belongs to no route; jobs of another route into the same namespace stay as they are) and the **coverage**: if Backup Sentinel would copy less than today's jobs (groups of no known guest – also in namespaces below, down to the job's depth –, of a cluster switched off, with another or no offsite route, unencrypted, or a job with `transfer-last` other than 1 or without `encrypted-only`/`verified-only`; without a recent observation the row is *Unknown*), the takeover is blocked until an admin confirms it explicitly (in the audit log). A guest today's job excludes with `exclude:` is pulled by Backup Sentinel only if its route setting says so; the preview names that difference.

On takeover Backup Sentinel remembers each matching sync job completely (owner and schedule included) **before** it loses its schedule (sync jobs have no `disable`); nothing is deleted.

#### The emergency sync job

For each active route Backup Sentinel keeps a sync job of its own, `bs-esync-…`, that fires **once**: at the next cycle start plus 2 hours that lies at least 2 hours ahead (date form `YYYY-MM-DD HH:MM`, the PBS's time zone). While Backup Sentinel runs it pushes it forward (in practice one change a week). It copies like the old job (`transfer-last=1`, `encrypted-only`, without `verified-only`, the old job's filters) and excludes the known guests with another or no offsite route. On *Stop* it is not pushed. A run is notified, and so is a job not pushed for 2 days.

#### Hand back

*Hand back …* first puts the route back to Dry-Run (no new pull), lets own running pulls finish, and gives each remembered job exactly its schedule back – except one that was deleted, scheduled again or changed otherwise since: that one stays as it is and is reported. The emergency sync job and idle slot jobs are deleted (busy ones once their pull ended).

#### Rights

On the **offsite PBS** (the one that pulls): `pbs-bootstrap.sh --conductor <offsite store> --conductor-remote <remote>/<source store> … --cluster-slug <slug>` gives user and token `DatastoreAdmin` on the offsite datastore and `RemoteSyncOperator` (`Remote.Audit` + `Remote.Read`) on exactly `/remote/<remote>/<source store>` – one line per source datastore, never the whole remote. `DatastoreAdmin` could also delete snapshots and groups; Backup Sentinel has no call that does and never sends `remove-vanished`. `--revoke` and `--dry-run` as before.

#### Protected snapshots

A sync does not carry PBS's `protected` flag. A pull skips everything older than the newest copy offsite: an older protected snapshot cannot be fetched any more once a newer copy is offsite; it is reported. Backup Sentinel protects the offsite copy while the offsite datastore itself is active.

## Cluster Onboarding

### PVE Cluster

1. Open the Settings page in the Backup Sentinel UI.
2. Enter a name and the PVE API URL, then click **Prepare Cluster**.
3. Copy the displayed bootstrap command and run it on **any node** of the Proxmox cluster:

```bash
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/proxmox-agent.sh) \
  --server-url https://backup-sentinel.example.com \
  --cluster-slug pve-prod \
  --enrollment-secret <one-time-secret>
```

The script will:
- Create the user `backup-sentinel@pve` (if missing) and the API token `<cluster-slug>-collector` (an existing one is replaced).
- Assign the role `PVEAuditor` on `/` and the custom role `BackupSentinelBackupList` (`Datastore.AllocateSpace`, `VM.Backup`, `VM.Config.Disk`) on `/` (see [Requirements](#requirements) for why).
- Send the token back to the Backup Sentinel API to complete registration.

4. Once the bootstrap completes, the cluster appears in the UI and the first sync begins automatically.

### PBS Connection

1. On the Settings page, find the cluster and click **Add PBS**.
2. Copy the displayed bootstrap command. There is nothing to enter: the script detects name and API URL itself.
3. Run it on the PBS host as root:

```bash
bash <(curl -fsSL https://backup-sentinel.example.com/bootstrap/pbs-agent.sh) \
  --server-url https://backup-sentinel.example.com \
  --cluster-slug pve-prod \
  --enrollment-secret <one-time-secret>
```

The command is valid for 24 hours. After that the settings page shows the button **Create a new command** instead; the old command stops working at once.

The script creates the user `backup-sentinel@pbs` and the API token `<cluster-slug>-collector`, grants both the read-only roles `Audit` on `/`, `RemoteAudit` on `/remote` and `DatastoreReader` on `/datastore` (see [Requirements](#requirements)) and registers the connection. The PBS name is the short host name, the API URL `https://<fqdn>:8007`. Optional flags:

- `--api-url URL` -- use this API URL instead of `https://<fqdn>:8007`, e.g. when Backup Sentinel reaches the PBS under another name.
- `--namespace NS` -- limit the connection to this namespace and its children (e.g. the target of a pull sync); without it only the root namespace is read. A re-run without `--namespace` keeps the namespace set in the UI.
- `--conductor STORE… --cluster-slug SLUG [--revoke] [--dry-run]` -- a separate mode for letting Backup Sentinel conduct datastores: grants the role `DatastoreAdmin` on exactly the named datastores to the existing user and token, registers nothing (see [Active operation per datastore](#active-operation-per-datastore)).

**Space per guest.** A click on a datastore's ring in the backup diagram lists the guests with backups there, and what their backups take. PBS has no such figure (chunks are shared between all backups of a datastore), so Backup Sentinel counts the chunks itself: it downloads the index files of each snapshot (`.fidx`/`.didx`, about 800 KB per 100 GB of disk) once, about 1 GB per PBS and sync, the guests with the smallest index files first, and keeps per guest which chunks its snapshots use. "Takes" is every chunk a guest's backups need. Over the list stand the datastore's size, what is in use and what is free, next to a circle of the whole size in its parts (the largest guests, the others, other use, free) with the percentage in use in its middle; the list ends with the counted total, every chunk once. Pointing at a part marks its rows. The number of chunks is exact; the size is the count times the mean chunk on disk as of the datastore's last garbage collection (4 MiB per chunk, uncompressed, before the first one), and never more than the datastore has in use: where that estimate would exceed it, a chunk is the use divided by the chunks counted. No chunk is read. Downloading index files needs more than `Audit`: grant the role `DatastoreReader` on the datastore to user and token, e.g. `proxmox-backup-manager acl update /datastore DatastoreReader --auth-id 'backup-sentinel@pbs'` and the same with `--auth-id 'backup-sentinel@pbs!<cluster-slug>-collector'`. This role also allows downloading backup contents; with client-side encrypted backups those are unreadable without the key, with unencrypted backups weigh that before granting it. The bootstrap script grants it since v3.29.1; on a PBS set up earlier, run the script again or grant the role by hand. Without the role the list says so and everything else works as before.

Each sync reads the logs of the backup tasks not seen yet (one short API call each, at most 150 per PBS and sync, so a newly registered PBS is caught up over several syncs). No index file and no chunk is read: the storage behind the datastore sees nothing of it.

---

## Appearance

There are two themes, each with a light and a dark colour set. The theme applies to the whole installation; light, dark or automatic is every user's own choice, with the switch in the header.

- **Neutral** (default): slate `#1E293B` (header, text), blue `#2563EB` (the main action of a page), teal `#0D9488` (running backups) on a light grey `#F5F7FA`. It cannot be changed.
- **Own:** the installation's colours. Under **Settings → Appearance** there is one colour set each for *Light* and *Dark* with the same fields, in groups: **Surfaces** (page, card, tile, chip, info surface), **Lines** (line, chip border), **Text** (text, secondary, info text), **Header** (surface, border, text, muted, active), **Button** (surface, text, border) and **Colours** (accent, accent text, running, inactive). A preview above each set shows the result at once, before saving.

The status colours (ok, warning, critical) belong to no theme: "critical" looks the same in every installation.

- **Contrast check:** ⚠ with the measured value appears beside a field when text is hard to read on its surface (WCAG: text ≥ 4.5:1; secondary text, "running" and the header's active item ≥ 3:1). It is saved anyway; the warning then stands above the form.
- **Copy from Neutral** sets every field of the own theme to the neutral values, as a starting point.
- While *Neutral* is selected, the own theme's colours stay stored.

Changes go to the settings audit, one entry per colour. The PDF report and the weekly report take header, accent and "running" from the light set.

**Coming from older versions:** the former setting with four base colours is carried on as the own theme, in the same tones as before. The "Custom CSS" field is gone; what it held is no longer served and is removed the next time the theme is saved. Its tones can be entered in the own theme's fields.

---

## Database Management

### Backup

The PostgreSQL data is stored in the `./postgres` volume. To create a logical backup:

```bash
docker compose exec postgres pg_dump -U backup_reports backup_reports > backup_$(date +%Y%m%d).sql
```

Alternatively run `./backup.sh` from the repository root (e.g. as a daily cron job). It reads `DB_USER` from `.env`, writes the roles and the application database to `./backup/<YYYY-MM-DD>.gz` and keeps the three most recent dumps. It leaves out the rows of the two index tables behind the space per guest (`pbs_group_chunks`, `pbs_snapshot_chunks`): they are a cache of several hundred MB that Backup Sentinel reads again from the PBS by itself; the tables themselves are in the dump, empty. After a dump is played back, the space per guest fills up again over the next syncs. `BACKUP_FULL=1` (in `.env` or on the command line) dumps these rows too. With `BACKUP_AGE_RECIPIENT` in `.env` (an [age](https://age-encryption.org) public key; `age` must be installed) the dump is encrypted to that key (`<YYYY-MM-DD>.gz.age`); the private key does not belong on this server. Without the variable the dump stays unencrypted — enough when the directory is copied off the host by a tool that encrypts itself (e.g. restic). Copy the dump to another host in any case. It contains the roles and the database with its `CREATE DATABASE`; restore it into a fresh instance (see [Reset](#reset), with the app stopped) via `gunzip -c backup/<date>.gz | docker compose exec -T postgres psql -U backup_reports postgres`.

### Restore

```bash
# Stop the app to prevent writes
docker compose stop backup-sentinel

# Restore
docker compose exec -T postgres psql -U backup_reports backup_reports < backup_20260401.sql

# Restart
docker compose up -d backup-sentinel
```

### Reset

To start with a fresh database, remove the volume and restart:

```bash
docker compose down --remove-orphans
rm -rf ./postgres
docker compose up -d
```

The application will automatically create all tables on startup via `db.init_db()`.

---

## HTTPS / Reverse Proxy

Backup Sentinel expects a reverse proxy to handle TLS termination. The OAuth2-Proxy container listens on port **4180** and should be the public-facing endpoint.

### Nginx Proxy Manager

1. Add a new proxy host pointing to the `oauth2-backup-sentinel` container on port `4180`.
2. Enable SSL with a Let's Encrypt certificate.
3. Ensure the proxy host is on the `shared-npm` Docker network.

### Traefik (labels)

```yaml
services:
  oauth2-backup-sentinel:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.bsentinel.rule=Host(`backup-sentinel.example.com`)"
      - "traefik.http.routers.bsentinel.tls.certresolver=letsencrypt"
      - "traefik.http.services.bsentinel.loadbalancer.server.port=4180"
```

### Plain Nginx (manual)

```nginx
server {
    listen 443 ssl http2;
    server_name backup-sentinel.example.com;

    ssl_certificate     /etc/letsencrypt/live/backup-sentinel.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/backup-sentinel.example.com/privkey.pem;

    # OAuth2-Proxy trusts these — must be set by the reverse proxy
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host  $host;

    # Don't buffer long-running sync log streams
    proxy_buffering off;
    proxy_read_timeout 300s;

    location / {
        proxy_pass http://127.0.0.1:4180;
    }
}
```

### Important Headers

OAuth2-Proxy sets `OAUTH2_PROXY_REVERSE_PROXY=true`, so it trusts `X-Forwarded-*` headers from the reverse proxy. Make sure your reverse proxy sets:

- `X-Forwarded-For`
- `X-Forwarded-Proto` (must be `https`)
- `X-Forwarded-Host`

### TLS certificates of PVE and PBS

Proxmox hosts usually serve a self-signed certificate. Backup Sentinel does not switch verification off for that; it remembers the certificate, as SSH does with a host key:

- If a system certificate authority vouches for the certificate (right name, not expired), it is trusted as it is. The host is then listed as "verified by a certificate authority", with the fingerprint of that certificate; renewals update it by themselves. If such a host later presents a certificate **no** authority vouches for, that is a changed certificate (see below), not a first contact — otherwise anyone in the network path could present a self-signed certificate and receive the API token.
- Otherwise its SHA-256 fingerprint is remembered on first contact, per host and port. If it equals the one the bootstrap script read on the host itself, the origin says "confirmed by the bootstrap script", else "on first contact".
- From then on only that certificate is accepted. If the host presents another one, the connection is dropped **before** an API token is sent; the sync fails with a message saying so.

Under **Settings → Clusters** every PVE and PBS carries a lock beside its symbol (the restore host under **Restore server**, beside its API token): green once a certificate is remembered for it, grey before the first contact, red while it presents a different one. Hovering shows where the trust comes from, since when, and the fingerprint. A host with a red lock gets a line below it with the new fingerprint. After renewing a certificate on purpose, compare that fingerprint with the one on the host (`pvenode cert info` or `proxmox-backup-manager cert info`) and choose **Accept the new certificate**. Pinning, changes, accepting and dismissing are in the audit log.

**Switching over from `BSENTINEL_INSECURE_SSL=true`:** with the variable set everything keeps working as before, but certificates are already pinned and changes reported. Once the list shows every host without a report, remove the variable and restart — from then on a change is refused. If a host keeps showing different certificates, several nodes answer under its address; point the API URL at one node, or use one CA-signed certificate for all.

---

## GitLab CI/CD Deployment

The repository includes a `.gitlab-ci.yml` with the following stages.

### Pipeline Stages

| Stage | Job |
|-------|-----|
| `lint` | `ruff check` and `ruff format --check` on `app`, `tests` and `scripts`. |
| `test` | The tests in eight fixed shards side by side (`python scripts/run_tests_parallel.py`, each shard with a database of its own; the split is in `tests/shard_weights.json`) against a `postgres:18` service. `BSENTINEL_DB_TESTS=1` is set, so the database tests (which truncate tables) run as well. |
| `test` (job `audit`) | `pip-audit` checks the dependencies in `requirements.txt` for known vulnerabilities. The job reports but does not block. |
| `test` (job `sbom`) | Since v4.20.2: writes the SBOM of the Python side (CycloneDX JSON, `cyclonedx-py environment` on an environment holding exactly `requirements.txt`, the indirect packages included) as the pipeline's artifact and dependency report. Reports, does not block. The SBOM of the whole image (OS packages too), as CycloneDX and SPDX, is attached to every GitHub release. Since v4.20.6 also the SBOMs of the other images of `docker-compose.yml` (PostgreSQL, oauth2-proxy), with a list of the digests they were made from: both are named by tag, so an installation that pulled at another time may run another build. |
| `build` (job `build-image`) | Release tags `vX.Y.Z` only: builds the image once and pushes it to the registry as `<repository>:vX.Y.Z` (see [Release images](#release-images)). Runs on the runner tagged `image-build`. If the job fails, no webhook is called. |
| `deploy` | Release tags `vX.Y.Z` only, after `build`: sends a `POST` to the URL of every CI/CD variable whose name starts with `DEPLOY_WEBHOOK`. A push to `main` without a tag deploys nothing. |

### Release images

A release (tag `vX.Y.Z`) is **built once** and pulled by the servers; no server builds it any more. Two pipelines build it, each for its registry:

| Where | Image | Tags | For whom |
|-------|-------|------|----------|
| GitHub Actions (`release.yml`) | `ghcr.io/wvogel/backup-sentinel` | `vX.Y.Z` and `latest` | public, the default in `docker-compose.yml` and `deploy.sh` |
| GitLab CI (job `build-image`) | the GitLab project's registry (`$CI_REGISTRY_IMAGE`) or `IMAGE_REPOSITORY` | `vX.Y.Z` | an internal installation of your own that should not depend on GitHub |

On ghcr.io `latest` always points to the highest version; a later patch of an older line does not take it back. The public image is the very one the SBOMs attached to the GitHub release describe.

**Using a registry of your own** (e.g. your GitLab's):

1. The runner tagged `image-build` needs Docker (a Docker executor with the host's Docker socket) and takes protected branches and tags only, which is why `v*` is a protected tag.
2. Without further variables the job pushes to the project's registry and logs in with the job token. For another target: `IMAGE_REPOSITORY` (registry/path without tag), `IMAGE_REGISTRY_USER` and `IMAGE_REGISTRY_PASSWORD` as protected CI/CD variables.
3. On the server log in once as the user `deploy.sh` runs as (root): `docker login <registry>` with a token that may only read (in GitLab a deploy token with `read_registry`).
4. Put `BSENTINEL_IMAGE=<registry>/<path>` into the server's `.env`.

The order of the stages makes sure the webhook is called only once the image is in the registry. If you deploy the public image with a webhook of your own on the same tag, mind this: the image reaches ghcr.io a few minutes after the tag. Until then `deploy.sh` stops without changing anything and can simply be run again.

### Hardened deploy chain

What reaches the server is decided by `deploy.sh` on the server — the copy from the release deployed before:

1. It fetches `main` and the tags and takes the **newest release tag** (`vX.Y.Z`) on `main`.
2. If the file `/etc/backup-sentinel/allowed_signers` exists on the server (or the path in `DEPLOY_ALLOWED_SIGNERS`), the release is deployed only if its tag carries a **valid signature** of a key listed there. The check runs before anything of the new release is checked out or run. Without the file nothing is checked (note in the log).
3. It pulls the image of that tag from the registry (`BSENTINEL_IMAGE`, otherwise the public one) — **before** the checkout moves to the new release. If the pull fails (image not there yet, not logged in to the registry), the deploy ends here and nothing has changed.
4. It switches to the tag, marks the image as `:latest`, hands `data/` and `reports/` to the application's user and only then swaps the containers (`docker compose up -d --no-build`). Afterwards it removes the images of earlier releases.
5. At the end (since v4.30.1) it writes the images of this repository that are there to the log and checks that both `:latest` and the running container are the image of this tag. If not, the script ends with an error message and the deploy counts as failed.

With `BSENTINEL_BUILD=true` the server builds the image itself instead (`docker compose build --no-cache`), also before the containers are swapped; if the build fails, the old version keeps running.

On the GitLab side this needs: `main` protected without force-push, tags `v*` protected (only maintainers may create them), `DEPLOY_WEBHOOK` as a protected variable.

**Setting up signed releases** (once): on the developer machine `git config gpg.format ssh`, `git config user.signingkey ~/.ssh/id_ed25519.pub`, `git config tag.gpgSign true`; on the server one line per authorised person in `/etc/backup-sentinel/allowed_signers`: `<e-mail> ssh-ed25519 AAAA…` (the public key). The file lives outside the repository on purpose: write access to the repository alone does not let anyone add themselves.

### CI/CD Variables

In **GitLab > Settings > CI/CD > Variables**, all of them as protected variables:

| Variable | Description |
|----------|-------------|
| `DEPLOY_WEBHOOK` (or `DEPLOY_WEBHOOK_<NAME>`) | URL that triggers the deploy on a server. Each variable is called once; a failing call fails the job. |
| `IMAGE_REPOSITORY` | Optional: where `build-image` pushes the release image (registry/path without tag). Without it: the project's registry. |
| `IMAGE_REGISTRY_USER`, `IMAGE_REGISTRY_PASSWORD` | Optional, with `IMAGE_REPOSITORY`: the login for that registry. Without them: the job token. |

There is no SSH connection and no `SSH_KEY`, `DEPLOY_USER` or `DEPLOY_HOST`. What the webhook does on the server is up to you; typically it runs `deploy.sh` (see [Updating](#updating)).

### Version

The version is set by hand in `APP_VERSION` in `app/config.py` (format `vMAJOR.MINOR.PATCH`, e.g. `v2.41.12`) and matches `CHANGELOG.md` and the git tags. It is not derived from the commit.

### GitHub Actions

On GitHub, `.github/workflows/` contains `ci.yml` (lint and tests on push and pull requests to `main`), `codeql.yml` (code scanning) and `release.yml` (creates a GitHub Release with the notes from `CHANGELOG.md` when a `v*.*.*` tag is pushed).

---

## Monitoring

### Health Endpoint

The application exposes a `/healthz` endpoint that checks database connectivity:

```bash
curl -s https://backup-sentinel.example.com/healthz
```

**Responses:**

- `200 OK` with `{"status": "ok", "version": "v2.41.12"}` -- Application and database are healthy; `version` is the running release (handy to confirm a deploy).
- `503 Service Unavailable` with `{"status": "degraded", "version": "…", "database": "<error>"}` -- Database is unreachable.

### Docker Health Check

The `backup-sentinel` container has a built-in health check that polls `/healthz` every 5 seconds. Use `docker compose ps` to verify the container is `healthy`.

### Prometheus Metrics

Backup Sentinel exposes Prometheus-compatible metrics at `/metrics` (no authentication required). The sync metrics cover the PVE sync only; PBS syncs are not included.

Exposed metrics:

- `backup_sentinel_cluster_sync_ok{cluster="..."}` -- Whether last sync succeeded (1/0)
- `backup_sentinel_cluster_sync_age_seconds{cluster="..."}` -- Seconds since last sync
- `backup_sentinel_cluster_sync_failures_total{cluster="..."}` -- Consecutive failed PVE syncs; reset to 0 on the next successful sync (despite the name, not a monotonic counter)
- `backup_sentinel_vm_backup_severity_count{cluster="...",severity="..."}` -- VMs per severity
- `backup_sentinel_unencrypted_backups_count{cluster="..."}` -- VMs with unencrypted backups
- `backup_sentinel_restore_overdue_count{cluster="..."}` -- VMs with overdue restore tests

Add to your Prometheus `scrape_configs`:

```yaml
- job_name: backup-sentinel
  static_configs:
    - targets: ['backup-sentinel.example.com']
  metrics_path: /metrics
  scheme: https
```

### Logging

By default, the application logs at `INFO` level. Set `BSENTINEL_DEBUG=true` to enable `DEBUG` level logging. Logs are written to stdout and can be viewed with:

```bash
docker compose logs -f backup-sentinel
```

The OAuth2-Proxy container uses Docker's local logging driver with a 10 MB / 3 file rotation.

---

## Updating

To update Backup Sentinel to the latest version:

```bash
cd /path/to/backup-sentinel
git pull
docker compose pull backup-sentinel   # the image of the newest release
docker compose up -d
```

This is for the public image, which also carries the tag `latest`. If you build from the checkout, use `docker compose up -d --build` instead of the last two lines.

Or use the included deploy script (as root):

```bash
DEPLOY_PATH=/path/to/backup-sentinel ./deploy.sh
```

`DEPLOY_PATH` must be set. The script fetches `main` and the tags, takes the newest release tag `vX.Y.Z`, pulls its image (`docker pull <BSENTINEL_IMAGE>:vX.Y.Z`) and marks it as `:latest`, sets the checkout to the tag with `git reset --hard` -- **local changes to tracked files are discarded** -- and starts with `docker compose up -d --no-build`. Files ignored by git such as `.env` stay. Afterwards it removes the images of earlier releases. A `docker compose up -d` by hand stays on the release deployed last, because `:latest` points to it locally. The steps in detail and the signature check: [Hardened deploy chain](#hardened-deploy-chain); a registry of your own: [Release images](#release-images).

**Coming from a version before v4.30.0:** until then every server built its image itself. The first update to v4.30.0 builds once more (it runs with the previous version's `deploy.sh`), from the next one on the image is pulled. If you use a registry of your own, set `BSENTINEL_IMAGE` and log the server in there before the next release arrives; without the entry the server pulls the public image from ghcr.io. To keep building yourself, set `BSENTINEL_BUILD=true`.

The script also hands `data/` and `reports/` to the user the application runs as inside the container (UID/GID taken from the release's image). Without that, e.g. the monthly report cannot be written ("Permission denied"). This needs root; otherwise the script prints a warning. When updating manually, fix the ownership once yourself: `chown -R 1000:1000 data reports`.

The application applies database migrations automatically on startup -- no manual migration steps are needed.

A running restore test survives an update: a restore that has already started keeps running on the restore host and is resumed after the restart. A run that was still before its restore at the restart (pre-flight, helper) is dropped and put back into the queue at its place.

### Rollback

If an update causes issues:

```bash
git checkout vX.Y.Z                                     # the earlier release
docker pull ghcr.io/wvogel/backup-sentinel:vX.Y.Z      # or <BSENTINEL_IMAGE>:vX.Y.Z
docker tag  ghcr.io/wvogel/backup-sentinel:vX.Y.Z ghcr.io/wvogel/backup-sentinel:latest
docker compose up -d
```

Images exist for releases from v4.30.0 on. For an older version or a single commit: `git checkout <commit-sha>` and `docker compose up -d --build`.

### Version Check

The current build version is shown in the UI footer and can also be checked via the health endpoint response or container logs at startup. The format is `vMAJOR.MINOR.PATCH` (e.g. `v2.41.10`), as in `CHANGELOG.md` and the git tags; `/healthz` returns it as `version`.


## Automated restore tests

Backup Sentinel can *prove* a restore, not just document it, by driving a **dedicated PVE-Restore scratch host** (Settings → Restore server) that holds the production PBS datastores locally (pull-synced, per datastore+namespace).

### Prerequisites

- **Dedicated, empty PVE host.** Nothing else may live on the host or its target storage — a hard reaper destroys, on startup and before/after every test, anything not owned by a running, known operation.
- **Local-only PBS datastores** that mirror the source exactly. Matching uses the exact 3-tuple `(PBS name, datastore, namespace)`. Anything the host does not see locally is *not auto-restorable* (no offsite backup) and is never queued.
- **SSH access** to the restore host (host, user, private key). That is all: the app derives the API URL from the SSH host and provisions the API token (`root@pam!b-sentinel`, no privilege separation) itself over SSH — the same SSH connection also drives the bridge, LXC/dnsmasq and reaper. The host key is pinned automatically on the first connection test. "Renew token" re-creates it at any time.
- **Guest-agent audit** (`VM.GuestAgent.Audit` or `VM.Monitor`) on the production cluster tokens for IP discovery; otherwise set the primary IP per VM manually.
  Only IPs on the VM's **real NICs** (MAC listed in the VM config) are probed; Docker bridges, `wg0` and other guest-internal interfaces are skipped. If the helper's DHCP handed out the IP, it is probed first.
- **VM restore from the PBS** (optional): "Chunks at once" and "Threads" set how many chunks a VM restore loads from the PBS in parallel and on how many threads it verifies, decompresses and decrypts them (`PBS_RESTORE_FETCH_CONCURRENCY`, `PBS_RESTORE_MAX_THREADS`; empty = the host's default, 16 / 4). Needs `libproxmox-backup-qemu0` 1.5.2 (PVE 8) or 2.0.1 (PVE 9) or later; the restore's task log names the values in effect ("fetching up to N chunks in parallel"). Higher values load the datastore with as many more concurrent reads. Does not apply to containers.
- **Management network** (static, no DHCP): interface/bridge, optional VLAN id and an IP range (from–to). One IP per helper; when exhausted the queue waits. The sandbox never talks outside, so no gateway and always /24.
- **Sandbox bridge**: a portless, VLAN-aware bridge (default `vmbr9`, MTU 1500) the app ensures idempotently over SSH — traffic never leaves the host. The restored VM's NICs are pinned to MTU 1500 on it, so a jumbo-frame source VM (`mtu=9000`) still starts. Before the start the app also removes PCI passthrough (`hostpciN`) and CPU and RAM affinity (`affinity`, `numaN` with `hostnodes`): the restore host has a different CPU, so the pinned cores or NUMA nodes may not exist there. `numa: 1` (NUMA emulation without host binding) stays.

### Operation

A global single-slot queue drains due, enabled VMs one at a time (never two active tests at once). The **cadence** is also the due interval (month/quarter/half-year/year → 30/91/182/365 days); the former criticality-based class is gone. Before each run the scheduler checks the VM fits the free space — **disk** on the target storage and host **RAM**. The host always keeps 10% of its RAM reserved, at least 10 GB; a VM that doesn't fit right now is skipped and the next one tried (no busy-spin — a pass ends once nothing fits and is retried on the next sync). The restore phase has no fixed timeout: it aborts only on a task error or a genuine stall (adaptive backstop). A `passed`/`limited` result resets the due clock, `failed`/`error` does not (retry cadence, default 1 week) and raises a notification. Optionally a failed environment is **held** for manual testing; multiple holds coexist (bounded by host RAM/disk). Live progress (percent, ETA, throughput) and host capacity (RAM bar, one ring per image storage) are shown at `/restore`; the menu bar tints the restore icon by queue state (green/amber/red, animated while a restore runs).

**How the test finds the VM's address.** Without a fixed IP, in this order: (1) the restored VM's guest agent reports it. (2) While no agent answers, the address the VM itself uses on the test network: the helper container listens to every ARP packet on its sandbox leg and keeps per network card (MAC from the VM config) the address – when the card comes up and whenever the VM looks for its gateway or a neighbour. That needs no agent in the VM, no DHCP, and works below any firewall in the guest; the helper sends nothing for it and never listens on the management leg. (3) Until then the address from the helper's DHCP. An address heard comes without a network size; the helper then takes a neighbouring address within a /30 as its own, which lies in any real subnet of the VM. The status tooltip says when which address was heard or reported.

**EFI disk does not fit the config.** Before the restore Backup Sentinel compares the firmware format the backup's config names (`efitype`, 2m when absent) with the size of the saved EFI disk (2m: 128 KiB, 4m: 528 KiB). An older firmware may still start on such a contradiction, a newer one stops before its first picture. The test VM therefore gets a fresh EFI disk in the config's format before its start and is then tested as usual; the run's tooltip names the finding. A green test means here: the backup starts after that one step. Remedy at the real VM: in a maintenance window remove the EFI disk and create it anew in the config's format.

**Custom CPU model.** A VM that uses a custom CPU model of the source cluster (`cpu: custom-…`, defined in its `/etc/pve/virtual-guest/cpu-models.conf`) meets a restore host that does not know it: PVE drops the line and would start the VM as `kvm64`, on which a guest's firmware can hang before its first picture. Backup Sentinel starts such a test VM with `host`; the run's tooltip names the replaced model. Standard types stay as they are.

**The VM's VLAN (found by itself since v4.47.0).** A VM that tags its interface itself (a firewall with its WAN on `vtnet0.2001`) sends its packets with that tag. With no VLAN entered in the VM's restore settings, the test network's ports of the VM and of the helper carry every VLAN, the environment's own stays untagged (the VM through `trunks`; the helper on the bridge itself by `bridge vlan add` once it runs, because a container's network line takes no VLAN ranges). The helper hears the VM's ARP packets with their tag, makes itself an interface in that VLAN (`sbx.<VLAN>`) and probes the VM over it; the run's tooltip names the VLAN with the address heard. A restored container is heard the same way since v4.54.4: its ports on the test network are opened for every VLAN on the bridge itself after its start, and the address heard is in the log with its VLAN; when its config names no address, the one heard is the test's. An entered VLAN still wins and goes the way it always did (the helper as an access port in that VLAN). A restore host that refuses the trunk runs the test without detection as before; the interface in the helper needs the host's kernel module `8021q`, which Backup Sentinel loads before it creates the helper.

**DNS refusal and time answer (in every test).** On the isolated test network no VM ever reaches a name or time server; each request would run into its timeout. A firewall that resolves its VPN peers at boot waits minutes that way. So the helper container stands in for whatever the VM takes for its gateway or name server: it answers the VM's ARP question for that address with its own network card, and every DNS query that then arrives at once with "no such name" (NXDOMAIN) in the asked server's name. Time requests (NTP) that arrive this way it answers with its own time, so a VM waiting for its clock at boot goes on; that helps only where the VM has its time server entered as an address (a name is refused, after all). Everything else is still dropped; nothing leaves the sandbox. ARP questions by which the VM checks whether its *own* address is free stay unanswered (it would see an address conflict otherwise), and so do addresses a card on the test network has already named as its own. The helper answers on the sandbox leg only. The status tooltip says how many name lookups were answered.

**The VM's screen.** While the VM boots and is probed, Backup Sentinel takes the restored VM's screen every 5 seconds: the QEMU monitor writes it into a file under `/tmp` on the restore host, which is fetched over the existing SSH connection (root) and removed at once. The running test's card shows the picture and renews it; the last picture stays with the run (▣ in the list) and goes with it. Wide screens are thinned to at most 1024 pixels. Only admins see the pictures – the screen can show whatever the guest shows. Containers have no screen. If the host gives no picture, the test runs unchanged; the log names the reason once. A container has no screen: for it Backup Sentinel reads the last 40 lines of its log since the start every 5 seconds instead (inside the container over `pct exec`: the journal; without one, the system log or the kernel's) and draws them as a picture in the look of a console, the newest line at the bottom. It sits where a VM's screen does and stays with the run the same way.

**When a test has passed.** As soon as every required check (ICMP or ARP, each TCP port) has answered at least once since the VM's start – not necessarily in the same probe round. Each round checks all ports at once with 2 seconds per connection; a guest under load answers one connection in time and misses the next. A check that was green once therefore stays green, with the time of its first answer. A service that fails again afterwards is not noticed.

**How long a test waits.** The probe window (timeout per VM, 5 minutes otherwise) is the wait for a guest in which nothing happens. While the guest is measurably working it starts anew with every pass: the restore host reports CPU load and bytes written per VM; half a CPU core or 1 MiB/s of writes counts as work. That covers a Windows VM that finishes installing updates on its first boot and answers nothing for minutes. 30 minutes after the start command the test ends in any case (a longer window of its own is kept). The running test's card then reads *VM still working · … at most*; the status tooltip says until when the guest worked and with which figures.

**VMs and LXC containers.** Both guest types are tested. A container is restored with `pct restore` onto a container-capable target storage (`content=rootdir`), booted with `pct start`, and probed exactly like a VM — liveness (ICMP/ARP) plus its configured TCP ports (for example a Corosync **Qdevice** on 5403). Containers have no QEMU agent, so their live IP comes from the `netN` config (a static `ip=`, otherwise the sandbox DHCP). In **Settings → Restore server** each target storage is marked **VM** (holds VM disks, `content=images`) and/or **CT** (holds a container rootfs, `content=rootdir`) so you can tick the right one per guest type. Spreading disks across several storages stays VM-only.

### Restore tests and the conductor

When a datastore is switched to **active** (Run, *Active operation*), a **scheduled** restore test reading from it starts only when the conductor allows it. The restore queue stays the same: it asks the conductor as its **last** check before the start (after the disk, RAM and benchmark checks), so it can only wait, never start anything extra. Exactly:

- A queued run is **held** only when it is scheduled (`scheduled`), its source datastore is *active* at that moment (read fresh from the database) and the conductor says "wait".
- **Dry run:** the conductor only records that it would wait ("Dry run: would wait"); the test starts as before.
- **Manually started tests** are never held; on an active datastore the decisions list says "Started manually despite: …".
- With no datastore in dry run or active, or with the source datastore off or not resolvable, the queue behaves exactly as before.

A restore test **waits** while its datastore cannot be read, the conductor is stopped or paused globally, the PBS is in maintenance, a garbage collection runs (or was just started) on the datastore, a prune of the same group runs, a **due GC** on the otherwise idle datastore goes first, a **slow** datastore already runs something heavy, or a **due verify** on an idle **slow** datastore goes first. On an active datastore it also waits while the conductor's view is older than 3 minutes or the check fails (the safe side); tests from other datastores run as before.

**Priority:** backup > sync > verify > restore test > GC, with one exception against starvation: a due GC on an otherwise idle datastore goes first. On a slow datastore a restore test gets its turn only when no verify can start there any more (up to v4.55 the waiting test took the gap between two verifies); on a fast one both run side by side. Backups always start, also beside a restore test. The conductor never aborts a restore test, and never aborts anything for one.

**A running restore test occupies its datastore** while it reads from the PBS (until the restore has finished copying, also between the disks of a guest with several disks; booting and probing occupy nothing): meanwhile no GC starts there, no verify on a slow datastore, and the tested guest's group is not pruned.

**With Backup Sentinel's own backups** (a cluster switched to active): on a **slow** datastore a queued test waits while a backup writes there (running, started in the same minute, or one that just ended and whose result Backup Sentinel is still collecting, at most 5 minutes); on a normal datastore it starts beside the backups. The wait is bounded by the night window: outside it no new backup starts, so the test runs at the latest when the night's backups into that datastore are through. A running restore test never holds back a backup (it takes no backup slot and no node) nor a pull; it holds back only the GC on its datastore, a new verify on a slow datastore and the prune of its own group.

**With Backup Sentinel's own pulls** (a route switched to active): a pull goes before a restore test. On a **slow** datastore a queued test waits while a pull reads out of it or writes into it (running, started in the same minute, or just ended and not yet settled, at most 5 minutes); on a normal datastore it starts beside the pull. A running restore test never holds a pull back: on a slow datastore the pull runs beside it and the next test waits. The wait is bounded by the route's windows (no pull starts outside them) and one pull per guest per cycle. PBS shows the source side of a pull as a `reader` task; Backup Sentinel does not take it for a restore (an open own pull from that datastore and group, or a running sync out of that datastore); the pull itself keeps the source busy.

**Hourly backups** (every N hours in the day) are backups like any other here. When backups and pulls flow all day on a slow datastore (N = 1, many guests), a scheduled test that has been queued for **12 hours** starts beside them anyway (never beside a verify, a GC, another restore or a prune of its group). Pulls keep their rule: they get the gaps between two slots and after the night's backups.

It shows in three places: the Run box of the cluster page (lane *Restore tests* with the tests that ran; held tests do not appear there, neither in the diagram nor as rows of its table – like backups and verifies waiting their turn), the PBS's maintenance light (a startable test counts as "due", a waiting one is listed without colour) and the restore page under the waiting run ("Waiting for the conductor: GC running on …"). When the conductor holds a scheduled test for 24 hours, a notification is sent (once per run). The queue, its pause, its self-heal and the watchdog are unchanged.

**Note:** the restore host must name the PBS the way Backup Sentinel knows it — as a registered PBS connection or one of its aliases (Settings → connections). Otherwise its tests are not gated by the conductor; the log says so once ("add the restore host's name as an alias").

### Protecting the restore host

The restore host is the most sensitive system of the installation: it holds a full copy of the backups including their keys, and it boots restored production systems. It needs the same protection as the PBS.

**What is on it:**

- the local PBS datastores (all mirrored backups) and, for encrypted backups, their keys under `/etc/pve/priv/storage/`;
- during a test, the restored VM with its real data; a **held** environment stays until it is released;
- an API token `root@pam!b-sentinel` without privilege separation.

**What Backup Sentinel takes care of:**

- Restored guests are attached only to the portless sandbox bridge; their traffic never leaves the host. The helper probes a guest only if the route goes out the sandbox leg (otherwise it aborts instead of reaching the production system).
- After every test and at every start the reaper deletes everything that does not belong to a running operation, disks included.
- The SSH host key is remembered on first connect; a changed key is refused. Token and SSH key are stored encrypted in the database.
- The helper agent accepts only requests carrying the app's token, which is a different one for every run.

**What operations must ensure:**

- Management access (SSH 22, API 8006) only from the management network and from Backup Sentinel; none from client networks.
- No other service and no other user on the host; updates as on the production nodes.
- The sandbox bridge has no physical port and no IP address on the host.
- Release held environments promptly — they contain real data.
- The SSH key is used for this host only; if in doubt, replace key and token (Settings → Restore server).
- The disks are encrypted or the host stands in an access-controlled room; they are wiped when it is decommissioned.
- The host belongs in the inventory of systems holding sensitive data (same protection level as the PBS).
