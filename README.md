# Backup Sentinel

[![CI](https://github.com/wvogel/backup-sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/wvogel/backup-sentinel/actions/workflows/ci.yml)
[![CodeQL](https://github.com/wvogel/backup-sentinel/actions/workflows/codeql.yml/badge.svg)](https://github.com/wvogel/backup-sentinel/actions/workflows/codeql.yml)
[![Release](https://img.shields.io/github/v/release/wvogel/backup-sentinel)](https://github.com/wvogel/backup-sentinel/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.15](https://img.shields.io/badge/python-3.15-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.116-009688.svg)](https://fastapi.tiangolo.com/)
[![PostgreSQL 18](https://img.shields.io/badge/PostgreSQL-18-336791.svg)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED.svg)](https://www.docker.com/)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://docs.astral.sh/ruff/)
[![Last commit](https://img.shields.io/github/last-commit/wvogel/backup-sentinel)](https://github.com/wvogel/backup-sentinel/commits/main)
[![Stars](https://img.shields.io/github/stars/wvogel/backup-sentinel?style=social)](https://github.com/wvogel/backup-sentinel/stargazers)

Compliance-focused monitoring for Proxmox backup infrastructure — read-only unless an admin lets Backup Sentinel conduct a cluster's backups, a PBS datastore's prune/GC/verify or an offsite route's pulls, or switches off PVE's own retention on a storage or backup job with a click. Track backup status, encryption, verification, and document restore tests across PVE clusters and PBS instances — aligned with NIST CSF 2.0 and NIS2 requirements.

![Overview](docs/screenshot-overview.png)

![Cluster detail](docs/screenshot-cluster.png)

![Architecture](docs/architecture-en.svg)

## Features

- **Overview** — A *Restore tests* box (queue, coverage, due, critical, the running restore live, restore-server capacity) and one row per cluster: PVE and PBS sync state as colored symbols, running backups and replications, tiles for nodes, VMs, critical, warnings, encryption and restore tests due
- **Cluster detail** — Per-VM backup status with 30-day history bars, protection (PBS copies, offsite), backup policy overrides, encryption audit
- **Backup topology** — Diagram of where backups go: PVE → PBS datastores → replicas (pull, push, local sync jobs), with datastore usage, fill-up forecast, per-namespace copy counts and live animation while data moves
- **Scheduled jobs and collisions** — every PVE backup job and PBS sync/prune/verify/GC job of a cluster in one box, plus where they really overlapped in the last 7 days (GC with verify, prune during GC, too many nodes writing to one datastore, a node in two passes)
- **Backup conductor settings** — admins set where each guest is backed up, how often and whether it gets an offsite copy (box *Run* in the cluster page's tab *Settings*, a column in the guest table whose cell expands the guest's row to its backup settings box (cadence counts for monitoring and the conductor alike), a selection bar for several guests, a gear at each datastore and at each registered PBS in the diagram, retention per namespace in the same tab, and per guest for its backup target and for its offsite copy, marked with a symbol in the guest table); fleecing and offsite are choices of the storages and routes that exist, prefilled from the existing jobs; defaults are inherited app → PBS → datastore/namespace → guest (settings tab *Run*), an empty field shows the inherited value in grey with its source. The cluster mode is `off`, `dry_run` or `active`; `active` is reached only through the checked takeover (the dry run records what Backup Sentinel would start and writes nothing)
- **GC now** — on a datastore Backup Sentinel conducts, an admin can ask for a garbage collection ahead of its interval; it starts as soon as the datastore is idle, and every other rule still applies
- **Week view and windows in the run timeline** — the timeline shows 6, 24 or 36 hours or the last seven days; the cluster's night and each offsite route's pull windows lie as a tint behind the bars
- **What a GC freed, what a pull copied** — an ended garbage collection shows the space it removed and what still waits for PBS's 24-hour grace, in the run table and in the hover of its bar
- **Back up now** — in a cluster whose backups Backup Sentinel conducts, an admin can request a backup of a single guest from its row, e.g. before an update: now or in the coming night, with an optional comment and a protection of the snapshot for a number of days (preset 7) that Backup Sentinel removes again afterwards, on the offsite copy as well. Requested backups come before the others that are due; every rule of the run still applies
- **Active operation per datastore (opt-in; start with one cluster, datastore or route you can restore from)** — Backup Sentinel **writes to Proxmox only where an admin switched a cluster, a datastore or a route to *active*** (`off` by default), and for the button *Switch off in PVE* (below). On an active datastore it runs prune per group, garbage collection and verify itself instead of the scheduled jobs: it takes them over through a checklist (in dry run, the role `DatastoreAdmin` for the token via `pbs-bootstrap.sh --conductor`, retention adopted from today's prune jobs, nothing deleted), keeps an emergency prune job per namespace for the case that Backup Sentinel disappears, follows protected snapshots to their offsite copies, offers global pause / stop / continue and *prepare for maintenance* per PBS, and hands everything back on a click. Scheduled restore tests reading from an active datastore wait for a moment the conductor allows (no GC there, on a slow datastore nothing else heavy, no stop, pause or PBS maintenance); the reports list what Backup Sentinel ran itself. The datastore's switch alone starts no backups and no syncs (backups follow a cluster's own switch, pulls a route's – below); it never deletes a snapshot or group by name, never aborts a garbage collection or a task it did not start, and does nothing on a datastore that is not active. See the admin guide, *Active operation per datastore*, and [ADR-0006](docs/adr/0006-sentinel-may-conduct-production.md)
- **Active operation per cluster (opt-in; start with one cluster, datastore or route you can restore from)** — a cluster switched to *active* (after a takeover from dry run that disables and remembers its PVE backup jobs) gets its guests' backups started by Backup Sentinel on PVE, per guest at the cadence set for it, with emergency backup jobs per target storage and cadence for the case that Backup Sentinel goes silent, pause / stop / continue per cluster and *Hand back* that restores the jobs exactly (or *No way back*, which closes the hand-back for good and trims the *Operation* tab). See the admin guide, *Active operation per cluster (backups)*
- **Offsite routes pulled by Backup Sentinel (opt-in; start with one cluster, datastore or route you can restore from)** — a route (source → offsite datastore) has its own switch *off → Dry-Run → active*; on an active route Backup Sentinel pulls each guest's group once per cycle inside the route's windows through sync jobs of its own without schedule (the group's owner kept, `remove-vanished` never sent), after a checked takeover that removes and remembers the schedule of the route's sync jobs; an emergency sync job fires once if Backup Sentinel goes silent; *Hand back* restores the schedules exactly. Rights via `pbs-bootstrap.sh --conductor <offsite store> --conductor-remote <remote>/<store>`. See the admin guide, *Pulling offsite routes itself*
- **Maintenance windows per cluster** — a planned pause of one cluster with a reason, one-time or weekly (15 minutes to 7 days, local time across DST): no backup and no offsite pull of its guests starts inside, what runs finishes, datastore duties go on; managed on the cluster's own *Maintenance* tab; while one holds it can be extended (+30 min, +1 h, +2 h) or ended with one click, there and on the Run tab; as a band in the timeline and as one wrench per window after the cluster's name (grey while planned, animated while it holds, linked to its edit form); a backup missed because of it is no alarm; audited and in the report
- **Hourly cadence (active clusters)** — a guest can be backed up every N hours (1–12) within its cluster's daytime window (default 07:00–19:00), on top of its nightly backup or instead of it; missed runs are not caught up, the retention must keep hourly snapshots (keep-hourly), offsite copies and emergency jobs stay daily
- **PVE prunes by itself** — where a PBS storage or a backup job in PVE carries its own retention (`prune-backups`, legacy `maxfiles`), PVE deletes old backups on the PBS after every backup, past Backup Sentinel and the PBS prune jobs. The cluster's *Readiness* tab (*Operation* while the cluster is active) warns about each of them (keep values, guests covered, which rule decides per namespace), whatever the conductor's mode. Admins can switch one off with *Switch off in PVE* (`prune-backups=keep-all=1`, after a confirm showing what stays; the original is remembered and can be restored; audited); the rights come from `proxmox-bootstrap.sh --conductor` (`--revoke`, `--dry-run`)
- **Space per guest** — A click on a datastore's ring lists what each guest's backups take there, counted from the snapshots' index files: read once per snapshot, no chunk is touched. Needs the role `DatastoreReader` on the datastore for the PBS token
- **Live progress** — Running backups (percent, ETA, throughput, "slow" hint) running PBS replications, and garbage collections and verifications on the PBS (animated symbols, progress rings on the datastores), refreshed every 30 s without reloading and only while a page is visible
- **Logs** — Sync logs and restore-test notes open in a dialog with one-click copy
- **Restore test documentation** — Record and track recovery tests (full, partial, file-based) for compliance evidence; the form sits in the Restore area (guests of all clusters at once), with a list of the latest manually documented tests
- **Automated restore testing** — A dedicated PVE-Restore scratch server restores each VM's latest complete backup on a per-VM schedule (month / quarter / half-year / year), boots it in a fully isolated sandbox, verifies it is up and on the network (ARP/ICMP liveness + optional TCP ports — so even a firewalled Windows guest is confirmed), then tears everything down — cancellable at any time, with the full log and result in the same restore-test data store. See [Automated restore testing](#automated-restore-testing)
- **NIS2 evidence report** — Monthly (and on-demand interim) PDF report proving gap-free backups against each VM's RPO and logged restore tests: executive overview, one page per cluster, restore test log, backup calendar and method; overall and per-cluster PDFs plus JSON, archived for audits; weekly HTML email summary
- **Notifications** — Gotify push for failed syncs, critical backups, slow backups, failed verifies, datastores filling up and anomalies (bundled, deduplicated, held back during quiet hours); SMTP email for sync outages over 24 h, the monthly PDF report and the weekly report; history with CSV export at `/notifications`
- **Multi-cluster** — Monitor multiple PVE clusters and PBS instances from one place
- **Monitoring** — `/healthz` and Prometheus metrics at `/metrics`
- **Governance** — NIST CSF 2.0 / NIS2 mapping (Identify, Protect, Detect, Recover), roles (viewer / operator / admin), pinned TLS certificates for PVE/PBS, append-only audit log with a hash chain, SHA-256 checksums on archived reports
- **Internationalization** — German and English UI with one-click switching
- **Theme** — Light, dark, and auto (system) modes; a neutral theme, or the installation's own colours for light and dark, set in a theme editor with live preview

## Requirements

- Docker & Docker Compose
- A reverse proxy such as [Nginx Proxy Manager](https://github.com/NginxProxyManager/nginx-proxy-manager)
- [OAuth2-Proxy](https://github.com/oauth2-proxy/oauth2-proxy) for authentication (included in `docker-compose.yml`)
- An OIDC-compatible identity provider (Keycloak, Azure Entra ID, Google, etc.)

## Quick Start

```bash
# Clone and configure
git clone https://github.com/wvogel/backup-sentinel.git
cd backup-sentinel
cp .env.example .env
cp oauth2-proxy.env.example oauth2-proxy.env

# Edit .env and oauth2-proxy.env with your values

# docker-compose.yml expects these two networks as external
docker network create shared-npm    2>/dev/null || true
docker network create shared-valkey 2>/dev/null || true

# Then start the stack: pulls the release image from ghcr.io, nothing is built
# (to build from this checkout instead: docker compose up -d --build)
docker compose up -d
```

The app will be available behind the OAuth2-Proxy on port 4180.

## Configuration

The most important variables are listed below. See [`.env.example`](.env.example) and the [full table in the Admin Guide](docs/admin-docs-en.md#environment-variables) for all of them.

| Variable | Description | Default |
|----------|-------------|---------|
| `APP_URL` | Public URL of the application | `https://backup-sentinel.example.com` |
| `DB_NAME` | PostgreSQL database name | `backup_reports` |
| `DB_USER` | PostgreSQL user | `backup_reports` |
| `DB_PASSWORD` | PostgreSQL password (also change `BSENTINEL_DATABASE_URL`) | `backup_reports` |
| `BSENTINEL_SECRET_KEY` | Fernet key that encrypts the secrets in the database (API tokens, credentials); required | *(empty)* |
| `BSENTINEL_ALLOW_ANONYMOUS` | Accept requests without a signed-in user — local development without a proxy only | `false` |
| `BSENTINEL_ADMINS` / `BSENTINEL_OPERATORS` | Roles by e-mail, user name or IdP group; both empty: every signed-in user is admin | *(empty)* |
| `BSENTINEL_DEFAULT_TIMEZONE` | Timezone for display | `Europe/Berlin` |
| `BSENTINEL_SYNC_INTERVAL_MINUTES` | Auto-sync interval | `60` |
| `BSENTINEL_IMAGE` | Repository of the release image (registry/path without tag) | `ghcr.io/wvogel/backup-sentinel` |

For OAuth2-Proxy configuration, see [`oauth2-proxy.env.example`](oauth2-proxy.env.example).

## Documentation

- [User Guide (English)](docs/user-docs-en.md) · [Benutzerhandbuch (Deutsch)](docs/user-docs-de.md)
- [Admin Guide (English)](docs/admin-docs-en.md) · [Admin-Handbuch (Deutsch)](docs/admin-docs-de.md)
- [Architecture (English)](docs/architecture-en.svg) · [Architektur (Deutsch)](docs/architecture-de.svg)

## Automated restore testing

Backup Sentinel can *prove* a backup restores, not just record that someone tried. It drives a **dedicated PVE-Restore scratch host** (configured under **Settings → Restore server**) that holds the production PBS datastores locally (pull-synced, per datastore+namespace). For each VM you enable it on, a global single-slot queue:

1. Restores the latest **complete** snapshot onto a configurable target storage (multiple storages with disk-class labels; large VMs spill across them), tracking live progress + ETA — no fixed timeout, abort only on a genuine stall, and **cancellable** at any time with a clean teardown.
2. Boots it in a **fully isolated sandbox**: a VLAN-aware, portless bridge (created the PVE-native way, one VLAN tag per environment) carries the restored guest and a dual-homed helper container (DHCP + probe agent); the worker reaches the helper over a separate static **management** network, never the sandbox. The restored guest and its helper are **named after the cluster + VM** (e.g. `prod-web` / `prod-web-helper`), not the reused vmids, so it is obvious what each one is. The guest's own PVE NIC firewall is dropped — the portless bridge is the isolation.
3. Finds the guest on the network and verifies it:
   - the live IP(s) come from the guest's **QEMU agent** — every IPv4 on the guest's **real NICs** (MAC listed in the VM config — Docker bridges, `wg0` and other guest-internal interfaces are skipped), with the subnet's **real size** (not assumed /24); the helper reaches each over the first free host it adds in that subnet. If the helper's DHCP handed out the guest's IP, that IP is probed first. A probe pass that times out is retried, not fatal — it keeps re-probing across a **per-VM timeout** (default 5 min), which you raise for slow-booting guests. A static guest, a DHCP guest (handed a management-range address), and an operator **override** (`ip/prefix` CIDR, with an optional **VLAN** for guests that tag internally) are all handled.
   - **liveness = ARP or ICMP** — ARP is answered even behind a guest firewall (e.g. a Windows "public" network that drops ICMP) — plus optional per-VM **TCP ports** (3389, 445, 443, 80, …); a check counts green if it passes on any reported IP.
4. Tears the environment down and **wipes** the scratch storage; a hard reaper guarantees nothing unknown is ever left behind, and the single-slot queue **self-heals** if a run is ever wedged (e.g. after a crash the host restarts from).

**VMs and LXC containers.** The same pipeline covers both guest types. A container is restored with `pct restore` onto a container-capable (`rootdir`) target storage, booted with `pct start`, and probed exactly like a VM — liveness plus its configured TCP ports (for example a Corosync **Qdevice** on 5403). A container has no QEMU guest agent, so its live IP comes from its `netN` config (a static `ip=`, otherwise the sandbox DHCP). The target-storage picker in **Settings → Restore server** marks each storage **VM** (holds VM disks, `content=images`) and/or **CT** (holds a container rootfs, `content=rootdir`), so you can tick the right ones for each guest kind. Per-disk spreading across storages stays VM-only.

Results (`passed` / `limited` / `failed`) and the complete log — including an **in-helper network diagnosis** when a run doesn't pass (bridge, VLANs, helper routes, and ICMP/ARP/TCP per guest IP, one fact per line; first of all what the restored VM's guest agent answered) — go into the existing restore-test store, each check with the time it first answered after the VM's start, so coverage, dashboards and reports keep working. A guest that is measurably working (CPU, disk writes) is waited for beyond the probe window, 30 minutes from its start at most; a running restore counts percent and finish time by the data the disks hold (read from the snapshot index), not by their full size; the helper answers a VM's name lookups on the test network with "no such name" and its time requests with the helper's time so a boot does not wait for DNS or NTP timeouts; the test finds the VLAN a VM tags itself by listening on every VLAN; the test finds a VM's address without a guest agent (the helper hears it in the VM's ARP packets on the isolated test network); the running test shows live what the guest is doing, with the VM's screen as a picture (working or quiet, CPU load, guest agent, each check answered or still waited for). Runs that did not fully pass can be deleted once the same guest passed later in the same month (one, all, or automatically). A failed test does **not** reset the due clock and re-queues on a retry cadence (default 1 week). Optionally a failed environment is **held** for manual inspection (re-test after a fix, then promote to a documented success); a held env keeps only the VM — its helper is discarded to free the management IP — and multiple holds coexist, bounded by host RAM/disk.

The `/restore` page also shows **live host capacity**: rings for RAM and each target storage, plus **Disk I/O local** and **Network** as dual-arc rings (outer = read / inbound, inner = write / outbound) — Disk I/O counts the host's own disks only (NFS/PBS traffic shows under Network), filled against the fastest *local* target storage's nominal throughput and the NIC's link rate, centre showing `%util` / link usage and the live MB/s. All of it comes from one combined `/proc` read per background refresh, so the host is never hammered.

**Operator prerequisites:** a dedicated, empty scratch PVE host (nothing else may live on it or its target storage); local-only PBS datastores mirroring production (names/namespaces must match exactly); an API token **and** an SSH key for the scratch host; the production cluster API tokens need `VM.GuestAgent.Audit` (or `VM.Monitor`) for IP discovery (otherwise set the primary IP manually per VM, as `ip` or `ip/prefix`); a reachable management IP range for the helpers. The design and operational details are in [the design doc](docs/superpowers/specs/2026-10-30-automated-restore-testing-design.md).

## Deployment

### GitLab CI/CD

`.gitlab-ci.yml` has these stages (plus a security scan and a GitLab release):

| Stage | What it does |
|-------|--------------|
| `lint` | `ruff check` and `ruff format --check` on `app`, `tests`, `scripts` |
| `test` | the tests in eight parallel shards (`scripts/run_tests_parallel.py`) against a `postgres:18` service (`BSENTINEL_DB_TESTS=1`, so the DB tests run too) |
| `build` | Only for release tags `vX.Y.Z`: builds the image once and pushes it to the registry as `<repository>:vX.Y.Z` (the GitLab project's registry, or `IMAGE_REPOSITORY`) |
| `deploy` | Only for release tags `vX.Y.Z`, once the image is pushed: sends a `POST` to every CI/CD variable whose name starts with `DEPLOY_WEBHOOK` (e.g. `DEPLOY_WEBHOOK_PROD`) |

There is no SSH step: the webhook endpoint on your server decides what happens, typically running [`deploy.sh`](deploy.sh), which pulls the image of the newest release tag and restarts the stack (see the [Admin Guide](docs/admin-docs-en.md#updating)). The version is set by hand in `APP_VERSION` in `app/config.py` (`vMAJOR.MINOR.PATCH`).

### GitHub Actions

`.github/workflows/` contains `ci.yml` (lint and tests on push and pull requests to `main`), `codeql.yml` (code scanning) and `release.yml` (when a `v*.*.*` tag is pushed: builds the image, pushes it to `ghcr.io/wvogel/backup-sentinel` as `vX.Y.Z` and `latest`, and creates a GitHub Release with the notes from `CHANGELOG.md` and the SBOMs).

### Release images

Every release is built once and pulled, not built on each server. `docker-compose.yml` starts `ghcr.io/wvogel/backup-sentinel:latest`; `deploy.sh` pulls the version tag. For a registry of your own set `BSENTINEL_IMAGE` (repository without tag) in `.env`; to build on the server instead, `BSENTINEL_BUILD=true`. Details: [Admin Guide](docs/admin-docs-en.md#release-images).

All application secrets (`DB_PASSWORD`, `BSENTINEL_SECRET_KEY`, OAuth2 credentials) are configured in `.env` and `oauth2-proxy.env` directly on the server — they are never stored in CI/CD or the repository.

## Project Structure

```
backup-sentinel/
├── app/                  # FastAPI application
│   ├── i18n/             # Translations (en.json, de.json)
│   ├── services/         # PVE/PBS clients, sync, topology, reports, notifications
│   ├── web/              # Route handlers
│   └── ...
├── templates/            # Jinja2 HTML templates
├── static/               # CSS, JS, favicon
├── scripts/              # Bootstrap shell scripts, local dev harness (dev.sh)
├── docs/                 # Documentation and architecture diagrams
├── docker-compose.yml    # Container orchestration
├── Dockerfile            # Application container
├── .env.example          # Environment variable template
└── oauth2-proxy.env.example  # OAuth2-Proxy configuration template
```

## Development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Run locally (requires PostgreSQL)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

For testing in a real browser there is a Docker harness without the login wall and with sample data: `./scripts/dev.sh` starts Postgres and the app using the `docker-compose.dev.yml` overlay and seeds the database. See [docs/dev-local.md](docs/dev-local.md).

## License

[MIT](LICENSE) — Copyright (c) 2026 Backup Sentinel Contributors
