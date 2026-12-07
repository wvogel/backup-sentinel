#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  proxmox-bootstrap.sh --server-url URL --cluster-slug SLUG --enrollment-secret SECRET
  proxmox-bootstrap.sh --conductor [--revoke] [--dry-run]

Run this script on a Proxmox VE node (as root).

--conductor (run once more, after the normal onboarding): lets Backup Sentinel switch
off PVE's own backup retention (the button "Switch off in PVE (In PVE abstellen)":
prune-backups=keep-all=1 on a PBS
storage or a backup job) and restore it. It adds exactly the privileges
Datastore.Allocate and Sys.Modify to Backup Sentinel's role BackupSentinelBackupList (on /,
so on every storage). Backup Sentinel sends nothing to PVE but that one property, and
only when an admin clicks the button. Re-running the normal onboarding resets the
role to its base privileges: run --conductor again afterwards.
  --revoke   remove exactly these two privileges again
  --dry-run  print what would be done and change nothing
EOF
}

SERVER_URL=""
CLUSTER_SLUG=""
ENROLLMENT_SECRET=""
CONDUCTOR=0
REVOKE=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server-url)
      SERVER_URL="$2"
      shift 2
      ;;
    --cluster-slug)
      CLUSTER_SLUG="$2"
      shift 2
      ;;
    --enrollment-secret)
      ENROLLMENT_SECRET="$2"
      shift 2
      ;;
    --conductor) CONDUCTOR=1; shift ;;
    --revoke)    REVOKE=1;    shift ;;
    --dry-run)   DRY_RUN=1;   shift ;;
    *)
      usage
      exit 1
      ;;
  esac
done

if [[ "$CONDUCTOR" == 1 ]]; then
  :  # conductor mode needs nothing else; it sends nothing to the server
elif [[ "$REVOKE" == 1 || "$DRY_RUN" == 1 ]]; then
  usage
  exit 1
elif [[ -z "$SERVER_URL" || -z "$CLUSTER_SLUG" || -z "$ENROLLMENT_SECRET" ]]; then
  usage
  exit 1
fi

if ! command -v pveum >/dev/null 2>&1; then
  echo "pveum not found. Run this on a Proxmox VE node." >&2
  exit 1
fi

ROLE="BackupSentinelBackupList"

# ── Conductor mode: two more privileges in Backup Sentinel's role, nothing else ─────
if [[ "$CONDUCTOR" == 1 ]]; then
  CONDUCTOR_PRIVS=("Datastore.Allocate" "Sys.Modify")
  if ! ROLES_JSON="$(pveum role list --output-format json 2>/dev/null)"; then
    echo "Could not read the role list; nothing was changed." >&2
    exit 1
  fi
  # One object per line (the document may be pretty-printed), then the line of Backup Sentinel's role.
  ROLE_LINE="$(printf '%s' "$ROLES_JSON" | tr -d ' \n\r\t' | sed 's/}/}\n/g' | grep -F -- "\"roleid\":\"${ROLE}\"" || true)"
  if [[ -z "$ROLE_LINE" ]]; then
    echo "Role ${ROLE} not found. Onboard the cluster with the normal command first." >&2
    exit 1
  fi
  CURRENT="$(printf '%s' "$ROLE_LINE" | sed -n 's/.*"privs":"\([^"]*\)".*/\1/p')"
  has_priv() {
    [[ ",${CURRENT}," == *",$1,"* ]]
  }
  CHANGE=()
  for PRIV in "${CONDUCTOR_PRIVS[@]}"; do
    if [[ "$REVOKE" == 1 ]]; then
      if ! has_priv "$PRIV"; then
        echo "absent: ${ROLE} ${PRIV}"
        continue
      fi
      CHANGE+=("$PRIV")
      if [[ "$DRY_RUN" == 1 ]]; then echo "would remove: ${ROLE} ${PRIV}"; fi
    else
      if has_priv "$PRIV"; then
        echo "present: ${ROLE} ${PRIV}"
        continue
      fi
      CHANGE+=("$PRIV")
      if [[ "$DRY_RUN" == 1 ]]; then echo "would add: ${ROLE} ${PRIV}"; fi
    fi
  done
  if [[ "$DRY_RUN" != 1 && ${#CHANGE[@]} -gt 0 ]]; then
    if [[ "$REVOKE" == 1 ]]; then
      # The role keeps everything else it has: exactly these two go.
      KEEP=()
      IFS=',' read -r -a HAVE <<< "$CURRENT"
      for PRIV in "${HAVE[@]}"; do
        if [[ -n "$PRIV" && "$PRIV" != "Datastore.Allocate" && "$PRIV" != "Sys.Modify" ]]; then
          KEEP+=("$PRIV")
        fi
      done
      REST="$(IFS=','; printf '%s' "${KEEP[*]}")"
      pveum role modify "$ROLE" --privs "$REST"
      DONE="removed"
    else
      ADD="$(IFS=','; printf '%s' "${CHANGE[*]}")"
      pveum role modify "$ROLE" --privs "$ADD" --append 1
      DONE="added"
    fi
    # Only once pveum succeeded (set -e stops the script on its failure, before this).
    for PRIV in "${CHANGE[@]}"; do
      echo "${DONE}: ${ROLE} ${PRIV}"
    done
  fi
  if [[ "$REVOKE" != 1 ]]; then
    echo ""
    echo "NOTE - what these two rights allow, plainly:"
    echo "  Datastore.Allocate on / : create, change and delete ANY storage of this cluster."
    echo "  Sys.Modify on /         : change node network, DNS, time, repositories, cluster options"
    echo "                            and every backup job."
    echo "Backup Sentinel has exactly two calls that use them (PUT /storage/<id> and"
    echo "PUT /cluster/backup/<id>, each with prune-backups only), and neither does any of the"
    echo "above; it sends them only when an admin clicks \"Switch off in PVE (In PVE abstellen)\""
    echo "or restores it."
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

API_USER="backup-sentinel@pve"
TOKEN_NAME="${CLUSTER_SLUG}-collector"
PROXMOX_NODE="$(hostname -s)"
FINGERPRINT="$(openssl x509 -in /etc/pve/local/pve-ssl.pem -noout -fingerprint -sha256 | cut -d= -f2)"

USER_ADD_OUTPUT="$(pveum user add "$API_USER" --comment "Backup Sentinel collector" 2>&1 || true)"
if [[ -n "$USER_ADD_OUTPUT" ]] && [[ "$USER_ADD_OUTPUT" != *"already exists"* ]]; then
  printf '%s\n' "$USER_ADD_OUTPUT" >&2
  exit 1
fi

# Read access everywhere. Listing backup volumes is not covered by it: PVE shows
# a backup only with Datastore.Allocate on the storage, or Datastore.AllocateSpace
# plus VM.Backup on the VM (check_volume_access in pve-storage). The custom role
# takes the narrower second way: no storage config changes. VM.Config.Disk adds
# the volume info of a VM's disks (GET …/storage/<id>/content/<volid>): how much
# a disk occupies, for the finish estimate of a running backup. PVE has no
# read-only privilege for it either; this one also allows changing a VM's disks.
ROLE_PRIVS="Datastore.AllocateSpace,VM.Backup,VM.Config.Disk"
if ! pveum role add "$ROLE" --privs "$ROLE_PRIVS" >/dev/null 2>&1; then
  pveum role modify "$ROLE" --privs "$ROLE_PRIVS"
fi
pveum aclmod / -user "$API_USER" -role PVEAuditor
pveum aclmod / -user "$API_USER" -role "$ROLE"

TOKEN_REMOVE_OUTPUT="$(pveum user token remove "$API_USER" "$TOKEN_NAME" 2>&1 || true)"
if [[ -n "$TOKEN_REMOVE_OUTPUT" ]] && [[ "$TOKEN_REMOVE_OUTPUT" != *"does not exist"* ]] && [[ "$TOKEN_REMOVE_OUTPUT" != *"not exist"* ]] && [[ "$TOKEN_REMOVE_OUTPUT" != *"no such token"* ]]; then
  printf '%s\n' "$TOKEN_REMOVE_OUTPUT" >&2
  exit 1
fi

TOKEN_OUTPUT=""
TOKEN_VALUE=""
if TOKEN_OUTPUT="$(pveum user token add "$API_USER" "$TOKEN_NAME" --privsep 0 --output-format json 2>/dev/null)"; then
  if command -v python3 >/dev/null 2>&1; then
    TOKEN_VALUE="$(printf '%s' "$TOKEN_OUTPUT" | python3 -c 'import json, sys; print(json.load(sys.stdin)["value"])')"
  else
    TOKEN_VALUE="$(printf '%s\n' "$TOKEN_OUTPUT" | sed -n 's/.*"value"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
  fi
else
  TOKEN_OUTPUT="$(pveum user token add "$API_USER" "$TOKEN_NAME" --privsep 0 2>&1 || true)"
  TOKEN_VALUE="$(printf '%s\n' "$TOKEN_OUTPUT" | awk -F'│' '/value/ {gsub(/^[[:space:]]+|[[:space:]]+$/, "", $3); if ($3 != "") {print $3; exit}}')"
fi

if [[ -z "$TOKEN_VALUE" ]]; then
  echo "Failed to extract token secret from pveum output:" >&2
  printf '%s\n' "$TOKEN_OUTPUT" >&2
  exit 1
fi

curl -fsSL -X POST "${SERVER_URL}/api/bootstrap/finalize" \
  -H "Content-Type: application/json" \
  -d "$(cat <<EOF
{
  "cluster_slug": "${CLUSTER_SLUG}",
  "enrollment_secret": "${ENROLLMENT_SECRET}",
  "proxmox_node": "${PROXMOX_NODE}",
  "api_user": "${API_USER}",
  "token_id": "${TOKEN_NAME}",
  "token_secret": "${TOKEN_VALUE}",
  "fingerprint": "${FINGERPRINT}"
}
EOF
)"

echo "Cluster ${CLUSTER_SLUG} registered successfully."
