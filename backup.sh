#!/bin/bash
set -euo pipefail

# cd to the directory where this script lives (= project root)
cd "$(dirname "$(readlink -f "$0")")"

# Load DB credentials from .env
if [ -f .env ]; then
  export $(grep -E '^(DB_(NAME|USER)|BACKUP_(AGE_RECIPIENT|FULL))=' .env | xargs)
fi

backup_name=$(date +'%Y-%m-%d')
backup_dir=./backup

mkdir -p "${backup_dir}"
chmod 700 "${backup_dir}"
umask 077

# The dump: roles first, then the application database with its CREATE DATABASE,
# so it is played back into a fresh instance the same way as before
# (`gunzip -c … | psql -U <user> postgres`).
#
# The rows of the two chunk index tables are left out: they are a cache of what
# the PBS index files say (several hundred MB of digests that do not compress)
# and Sentinel reads them again from the PBS by itself. The tables themselves
# are in the dump, empty. After playing a dump back, the space per guest fills
# up again over the next syncs. BACKUP_FULL=1 dumps their rows too.
db_user="${DB_USER:-backup_reports}"
db_name="${DB_NAME:-backup_reports}"
skip=(--exclude-table-data=pbs_group_chunks --exclude-table-data=pbs_snapshot_chunks)
if [ "${BACKUP_FULL:-}" = "1" ]; then
  skip=()
fi

dump() {
  docker compose exec -T postgres pg_dumpall -U "${db_user}" --globals-only
  docker compose exec -T postgres pg_dump -U "${db_user}" --create ${skip[@]+"${skip[@]}"} "${db_name}"
}

# With BACKUP_AGE_RECIPIENT (an age public key, "age1...") in .env the dump is
# encrypted to that key: the matching private key is kept somewhere else, so
# this host cannot read its own dumps. Without it the dump is plain (the API
# tokens in it are encrypted with BSENTINEL_SECRET_KEY) — fine when the backup
# directory is copied off the host by a tool that encrypts itself, e.g. restic.
if [ -n "${BACKUP_AGE_RECIPIENT:-}" ]; then
  command -v age >/dev/null 2>&1 || { echo "BACKUP_AGE_RECIPIENT is set but 'age' is not installed" >&2; exit 1; }
  dump | gzip | age -r "${BACKUP_AGE_RECIPIENT}" > "${backup_dir}/${backup_name}.gz.age"
else
  dump | gzip > "${backup_dir}/${backup_name}.gz"
fi

# Keep only the 3 most recent backups
cd "${backup_dir}"
ls -1t *.gz *.gz.age 2>/dev/null | tail -n +4 | xargs -r rm -f
