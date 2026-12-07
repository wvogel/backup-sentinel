#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  pbs-bootstrap.sh --server-url URL --cluster-slug SLUG --enrollment-secret SECRET \
                   [--api-url URL] [--namespace NS]
  pbs-bootstrap.sh --conductor STORE [STORE ...] [--conductor-remote REMOTE/STORE ...] --cluster-slug SLUG
                   [--revoke] [--dry-run]
  pbs-bootstrap.sh --conductor-remote REMOTE/STORE [...] --cluster-slug SLUG [--revoke] [--dry-run]

Run this script on a Proxmox Backup Server node (as root).
--namespace limits the cluster to that namespace and its children, e.g. the
target of a pull sync; without it only the root namespace is read.
The user and token receive read-only access: role Audit on /, role
RemoteAudit on /remote (sync jobs) and role DatastoreReader on /datastore
(to read the snapshots' index files).

--conductor (run once more, after the normal onboarding): lets Backup Sentinel
conduct prune, garbage collection and verify on the named datastores. It gives the
EXISTING user and token of that cluster the role DatastoreAdmin on
/datastore/STORE for exactly the stores named (never on / or /datastore); the
other roles stay as they are. PBS has no smaller built-in role that may start a
garbage collection. DatastoreAdmin could also delete snapshots and groups;
Backup Sentinel has no call that does. A datastore is only conducted once an
admin switches it to "active" in Backup Sentinel.
  --conductor-remote REMOTE/STORE (on the PULLING, offsite PBS, with --conductor naming its offsite
             datastore): lets Backup Sentinel pull a route itself once an admin switches the route to "active".
             It gives the role RemoteSyncOperator (Remote.Audit + Remote.Read) on exactly
             /remote/REMOTE/STORE - one line per source datastore, never the whole remote; PBS checks
             Remote.Read on that path. Backup Sentinel never sends remove-vanished and never changes a group's owner.
  --revoke   remove exactly these ACL lines again
  --dry-run  print what would be done and change nothing
EOF
}

SERVER_URL=""
CLUSTER_SLUG=""
ENROLLMENT_SECRET=""
API_URL_OVERRIDE=""
NAMESPACE=""
NAMESPACE_SET=0
CONDUCTOR=0
CONDUCTOR_STORES=()
CONDUCTOR_REMOTES=()
REVOKE=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server-url)        SERVER_URL="$2";         shift 2 ;;
    --cluster-slug)      CLUSTER_SLUG="$2";       shift 2 ;;
    --enrollment-secret) ENROLLMENT_SECRET="$2";  shift 2 ;;
    --api-url)           API_URL_OVERRIDE="$2";   shift 2 ;;
    --namespace)         NAMESPACE="$2"; NAMESPACE_SET=1; shift 2 ;;
    --conductor)
      CONDUCTOR=1; shift
      while [[ $# -gt 0 && "$1" != --* ]]; do
        CONDUCTOR_STORES+=("$1"); shift
      done
      ;;
    --conductor-remote)
      CONDUCTOR=1; shift
      while [[ $# -gt 0 && "$1" != --* ]]; do
        CONDUCTOR_REMOTES+=("$1"); shift
      done
      ;;
    --revoke)            REVOKE=1;  shift ;;
    --dry-run)           DRY_RUN=1; shift ;;
    *) usage; exit 1 ;;
  esac
done

if [[ "$CONDUCTOR" == 1 ]]; then
  # Conductor mode needs the stores and the cluster slug (it names the token); it sends nothing to the server.
  # --conductor-remote alone (e.g. to revoke only the Remote.Read lines) is allowed: DatastoreAdmin stays.
  if [[ ( ${#CONDUCTOR_STORES[@]} -eq 0 && ${#CONDUCTOR_REMOTES[@]} -eq 0 ) || -z "$CLUSTER_SLUG" ]]; then
    usage
    exit 1
  fi
elif [[ "$REVOKE" == 1 || "$DRY_RUN" == 1 ]]; then
  usage
  exit 1
elif [[ -z "$SERVER_URL" || -z "$CLUSTER_SLUG" || -z "$ENROLLMENT_SECRET" ]]; then
  usage
  exit 1
fi

if ! command -v proxmox-backup-manager >/dev/null 2>&1; then
  echo "proxmox-backup-manager not found. Run this on a Proxmox Backup Server node." >&2
  exit 1
fi

API_USER="backup-sentinel@pbs"
TOKEN_NAME="${CLUSTER_SLUG}-collector"

# ── Conductor mode: DatastoreAdmin on the named datastores, nothing else ─────
if [[ "$CONDUCTOR" == 1 ]]; then
  CONDUCTOR_ROLE="DatastoreAdmin"
  CONDUCTOR_TOKEN_ID="${API_USER}!${TOKEN_NAME}"

  for STORE in "${CONDUCTOR_STORES[@]+"${CONDUCTOR_STORES[@]}"}"; do
    # A PBS datastore id: never a path, never "/" (the role must not reach other datastores).
    if [[ ! "$STORE" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
      echo "Not a datastore name: '${STORE}'" >&2
      exit 1
    fi
  done
  for REMOTE_STORE in "${CONDUCTOR_REMOTES[@]+"${CONDUCTOR_REMOTES[@]}"}"; do
    # REMOTE/STORE: a remote name and a datastore name, nothing else (never the whole remote, never a path).
    if [[ ! "$REMOTE_STORE" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
      echo "Not REMOTE/STORE: '${REMOTE_STORE}'" >&2
      exit 1
    fi
  done

  # The token, matched WHOLE (its name or its full id as "tokenid"), never as a part of another token's name.
  TOKENS_RAW="$(proxmox-backup-manager user list-tokens "$API_USER" --output-format json 2>/dev/null || true)"
  TOKENS_FLAT="$(printf '%s' "$TOKENS_RAW" | tr -d ' \n\r\t')"
  # Expected: a JSON list, empty or of objects that carry "tokenid". Anything else is not "no token".
  if [[ "$TOKENS_FLAT" != "["*"]" || ( "$TOKENS_FLAT" != "[]" && "$TOKENS_FLAT" != *'"tokenid":'* ) ]]; then
    echo "Could not read the token list of ${API_USER}: expected a JSON list of objects with \"tokenid\"" \
      "(proxmox-backup-manager user list-tokens --output-format json), received: $(printf '%s' "$TOKENS_RAW" \
      | tr '\n\r\t' '   ' | cut -c1-200)" >&2
    exit 1
  fi
  if [[ "$TOKENS_FLAT" != *"\"tokenid\":\"${TOKEN_NAME}\""* \
     && "$TOKENS_FLAT" != *"\"tokenid\":\"${CONDUCTOR_TOKEN_ID}\""* ]]; then
    echo "Token ${CONDUCTOR_TOKEN_ID} not found. Onboard the cluster with the normal command first." >&2
    exit 1
  fi

  # The current ACL, flattened to one object per line (the document is pretty-printed on a real PBS).
  if ! ACL_JSON="$(proxmox-backup-manager acl list --output-format json 2>/dev/null)"; then
    echo "Could not read the ACL list; nothing was changed." >&2
    exit 1
  fi
  ACL_FLAT="$(printf '%s' "$ACL_JSON" | tr -d ' \n\r\t' | sed 's/}/}\n/g')"

  acl_present() {  # path role auth-id
    printf '%s\n' "$ACL_FLAT" \
      | grep -F -- "\"path\":\"$1\"" \
      | grep -F -- "\"roleid\":\"$2\"" \
      | grep -F -- "\"ugid\":\"$3\"" >/dev/null
  }

  apply_line() {  # path role auth-id
    local ACL_PATH="$1" ROLE="$2" AUTH_ID="$3"
    local LINE="${ACL_PATH} ${ROLE} ${AUTH_ID}"
    if [[ "$REVOKE" == 1 ]]; then
      if ! acl_present "$ACL_PATH" "$ROLE" "$AUTH_ID"; then
        echo "absent: ${LINE}"
      elif [[ "$DRY_RUN" == 1 ]]; then
        echo "would remove: ${LINE}"
      else
        proxmox-backup-manager acl update "$ACL_PATH" "$ROLE" --auth-id "$AUTH_ID" --delete 1
        echo "removed: ${LINE}"
      fi
    else
      if acl_present "$ACL_PATH" "$ROLE" "$AUTH_ID"; then
        echo "present: ${LINE}"
      elif [[ "$DRY_RUN" == 1 ]]; then
        echo "would add: ${LINE}"
      else
        proxmox-backup-manager acl update "$ACL_PATH" "$ROLE" --auth-id "$AUTH_ID" --propagate 1
        echo "added: ${LINE}"
      fi
    fi
  }

  for STORE in "${CONDUCTOR_STORES[@]+"${CONDUCTOR_STORES[@]}"}"; do
    for AUTH_ID in "$API_USER" "$CONDUCTOR_TOKEN_ID"; do
      apply_line "/datastore/${STORE}" "$CONDUCTOR_ROLE" "$AUTH_ID"
    done
  done
  # stage 4: offsite - Remote.Read on exactly each source datastore of a route
  other_token_has() {  # path role: a token of the user other than this cluster's has that line
    printf '%s\n' "$ACL_FLAT" \
      | grep -F -- "\"path\":\"$1\"" \
      | grep -F -- "\"roleid\":\"$2\"" \
      | grep -F -- "\"ugid\":\"${API_USER}!" \
      | grep -vF -- "\"ugid\":\"${CONDUCTOR_TOKEN_ID}\"" >/dev/null
  }
  for REMOTE_STORE in "${CONDUCTOR_REMOTES[@]+"${CONDUCTOR_REMOTES[@]}"}"; do
    REMOTE_PATH="/remote/${REMOTE_STORE}"
    apply_line "$REMOTE_PATH" "RemoteSyncOperator" "$CONDUCTOR_TOKEN_ID"
    if [[ "$REVOKE" == 1 ]] && other_token_has "$REMOTE_PATH" "RemoteSyncOperator"; then
      # another cluster's token of the same user still pulls through this path: its user line stays
      echo "kept: ${REMOTE_PATH} RemoteSyncOperator ${API_USER} (another token of ${API_USER} still has a line there)"
    else
      apply_line "$REMOTE_PATH" "RemoteSyncOperator" "$API_USER"
    fi
  done

  if [[ "$REVOKE" != 1 && ${#CONDUCTOR_STORES[@]} -gt 0 ]]; then
    echo ""
    echo "WARNING: the role ${CONDUCTOR_ROLE} could also delete snapshots and groups on these"
    echo "datastores. Backup Sentinel has no call that does; it only starts prune, garbage"
    echo "collection and verify, and only for a datastore an admin switches to 'active'."
  fi
  if [[ "$DRY_RUN" == 1 ]]; then
    echo "(dry run: nothing was changed)"
  fi
  exit 0
fi

if ! command -v openssl >/dev/null 2>&1; then
  echo "openssl not found." >&2
  exit 1
fi
PBS_HOST="$(hostname -f)"
if [[ -n "$API_URL_OVERRIDE" ]]; then
  PBS_API_URL="$API_URL_OVERRIDE"
else
  PBS_API_URL="https://${PBS_HOST}:8007"
fi

# ── Create PBS user ──────────────────────────────────────────────────────────
USER_OUT="$(proxmox-backup-manager user create "$API_USER" \
  --comment "Backup Sentinel collector" 2>&1 || true)"
if [[ -n "$USER_OUT" ]] && [[ "$USER_OUT" != *"already exists"* ]] && [[ "$USER_OUT" != *"duplicate"* ]]; then
  printf '%s\n' "$USER_OUT" >&2
  exit 1
fi

# ── Create API token ─────────────────────────────────────────────────────────
# Remove existing token first (idempotent re-run)
proxmox-backup-manager user delete-token "$API_USER" "$TOKEN_NAME" 2>/dev/null || true

TOKEN_OUTPUT=""
TOKEN_SECRET=""
TOKEN_OUTPUT="$(proxmox-backup-manager user generate-token "$API_USER" "$TOKEN_NAME" 2>&1 || true)"

# Output looks like:  Result: { "tokenid": "...", "value": "UUID" }
TOKEN_SECRET="$(printf '%s' "$TOKEN_OUTPUT" | \
  sed -n 's/.*"value"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"

if [[ -z "$TOKEN_SECRET" ]]; then
  echo "Failed to extract token secret from proxmox-backup-manager output:" >&2
  printf '%s\n' "$TOKEN_OUTPUT" >&2
  exit 1
fi

TOKEN_ID="${API_USER}!${TOKEN_NAME}"

# ── Grant read-only access for user AND token ────────────────────────────────
# PBS uses privilege separation: effective perms = user perms ∩ token perms
# Both need the roles, otherwise the intersection is empty. Audit covers
# datastores, namespaces, snapshots, usage, local sync jobs and task logs. DatastoreReader on the datastores adds the one
# thing Audit does not allow: downloading a snapshot's index files, from which
# the space per guest is counted (it also allows downloading backup contents).
for AUTH_ID in "${API_USER}" "${TOKEN_ID}"; do
  proxmox-backup-manager acl update / Audit \
    --auth-id "${AUTH_ID}" --propagate 1
  proxmox-backup-manager acl update /datastore DatastoreReader \
    --auth-id "${AUTH_ID}" --propagate 1
  # Without Remote.Audit PBS lists no sync job that pulls from or pushes to a
  # remote, and no remote: the copies would vanish from the backup diagram.
  proxmox-backup-manager acl update /remote RemoteAudit \
    --auth-id "${AUTH_ID}" --propagate 1
done

# ── TLS fingerprint ──────────────────────────────────────────────────────────
CERT_FILE="/etc/proxmox-backup/proxy.pem"
if [[ ! -f "$CERT_FILE" ]]; then
  CERT_FILE="/etc/proxmox-backup/tls/server.pem"
fi
if [[ ! -f "$CERT_FILE" ]]; then
  CERT_FILE="/etc/proxmox-backup/ssl/pve-ssl.pem"
fi
FINGERPRINT=""
if [[ -f "$CERT_FILE" ]]; then
  FINGERPRINT="$(openssl x509 -in "$CERT_FILE" -noout -fingerprint -sha256 | cut -d= -f2)"
fi

# ── PBS display name ─────────────────────────────────────────────────────────
PBS_NAME="$(hostname -s)"

# ── Register with backup-sentinel ─────────────────────────────────────────────
# Re-runs without --namespace keep the namespace configured in the UI.
# Sent as a JSON body on stdin: the secrets appear neither in the URL (proxies
# log it) nor in the process list.
json_str() {
  local s="${1//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '"%s"' "$s"
}
NAMESPACE_JSON=""
if [[ "$NAMESPACE_SET" == 1 ]]; then
  NAMESPACE_JSON=", \"namespace\": $(json_str "$NAMESPACE")"
fi
if ! curl -fsSL -X POST "${SERVER_URL}/api/bootstrap/pbs-finalize" \
  -H "Content-Type: application/json" \
  --data-binary @- <<JSON
{
  "cluster_slug": $(json_str "$CLUSTER_SLUG"),
  "enrollment_secret": $(json_str "$ENROLLMENT_SECRET"),
  "name": $(json_str "$PBS_NAME"),
  "api_url": $(json_str "$PBS_API_URL"),
  "api_token_id": $(json_str "$TOKEN_ID"),
  "api_token_secret": $(json_str "$TOKEN_SECRET"),
  "fingerprint": $(json_str "$FINGERPRINT")${NAMESPACE_JSON}
}
JSON
then
  echo "Registration refused. The onboarding command is valid for 24 hours:" >&2
  echo "create a new one in Backup Sentinel under Settings and run it again." >&2
  exit 1
fi

echo ""
echo "PBS ${PBS_NAME} registered for cluster '${CLUSTER_SLUG}'."
