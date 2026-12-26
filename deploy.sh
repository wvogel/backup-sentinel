#!/usr/bin/env bash
# Deploys the newest release tag on origin/main. Run on the server by the deploy
# webhook; this copy on disk is the one from the release deployed before, so it
# is the checked-in, already-running version that decides what comes next.
set -euo pipefail

cd "$DEPLOY_PATH"
git fetch --force --tags origin main

# Only releases are deployed: the newest vX.Y.Z tag reachable from main. A
# commit pushed to main without a release tag changes nothing here.
tag="$(git describe --tags --abbrev=0 --match 'v[0-9]*' origin/main)"

# Signed releases: once the file with the allowed signers exists on this server
# (outside the repository), a release is deployed only if its tag carries a
# valid signature of one of them. Checked BEFORE anything of the new release is
# checked out or run. Format: "<e-mail> ssh-ed25519 AAAA..." (git's
# gpg.ssh.allowedSignersFile); GPG-signed tags are checked against the keyring.
signers="${DEPLOY_ALLOWED_SIGNERS:-/etc/backup-sentinel/allowed_signers}"
if [ -f "$signers" ]; then
  if ! git -c gpg.ssh.allowedSignersFile="$signers" verify-tag "$tag"; then
    echo "REFUSED: release $tag has no valid signature of an allowed signer ($signers)" >&2
    exit 1
  fi
  echo "Signature of $tag verified"
else
  echo "NOTE: $signers not found, the signature of $tag is not checked" >&2
fi

# The image of the release. docker-compose.yml starts "<repository>:latest", the
# repository being BSENTINEL_IMAGE (environment or .env) or the project's public
# one; the default here is the one in docker-compose.yml.
setting() {
  sed -n "s/^$1=//p" .env 2>/dev/null | tail -n 1 | tr -d "\"'"
}
repository="${BSENTINEL_IMAGE:-$(setting BSENTINEL_IMAGE)}"
repository="${repository:-ghcr.io/wvogel/backup-sentinel}"
build="${BSENTINEL_BUILD:-$(setting BSENTINEL_BUILD)}"

if [ "$build" = "true" ]; then
  # A fork with changes of its own builds here. Build first, swap afterwards:
  # a failed build leaves the running version up.
  git reset --hard "$tag"
  docker compose build --no-cache
else
  # The release pipeline built the image once and pushed it as
  # <repository>:vX.Y.Z. Pulled BEFORE the checkout moves: a failed pull (image
  # not pushed yet, not logged in to the registry) ends the deploy here with
  # nothing changed. Marked ":latest" it is the one compose starts, so a
  # `docker compose up -d` by hand stays on the release deployed last.
  echo "Pulling $repository:$tag"
  docker pull "$repository:$tag"
  git reset --hard "$tag"
  docker tag "$repository:$tag" "$repository:latest"
fi

# The app runs as an unprivileged user; the mounted host directories must
# belong to it, or e.g. the monthly report cannot be written. Its UID/GID
# come from the image of this release, so a change in the Dockerfile follows.
owner="$(docker compose run --rm --no-deps -T --entrypoint sh backup-sentinel -c 'echo "$(id -u):$(id -g)"')"
for dir in data reports; do
  mkdir -p "$dir"
  if ! chown -R "$owner" "$dir"; then
    echo "WARNING: cannot hand $DEPLOY_PATH/$dir to $owner (run deploy.sh as root)" >&2
  fi
done

docker compose up -d --remove-orphans --no-build

# The images of earlier releases have had their day.
if [ "$build" != "true" ]; then
  docker images --format '{{.Repository}}:{{.Tag}}' --filter "reference=$repository" |
    { grep -v -e ":$tag\$" -e ':latest$' || true; } |
    while read -r old; do docker rmi "$old" >/dev/null 2>&1 || true; done

  # Proof in the deploy log: what is there under this name, and that both
  # ":latest" (what a `docker compose up -d` by hand starts) and the running
  # container are the image of this release. If not, the deploy counts as failed.
  echo "Images of $repository:"
  docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}' --filter "reference=$repository"
  pulled="$(docker image inspect --format '{{.Id}}' "$repository:$tag")"
  latest="$(docker image inspect --format '{{.Id}}' "$repository:latest" 2>/dev/null || true)"
  running="$(docker inspect --format '{{.Image}}' "$(docker compose ps -q backup-sentinel)")"
  if [ "$latest" != "$pulled" ]; then
    echo "ERROR: $repository:latest is ${latest:-missing}, not the image of $tag ($pulled)" >&2
    exit 1
  fi
  if [ "$running" != "$pulled" ]; then
    echo "ERROR: the container runs $running, not the image of $tag ($pulled)" >&2
    exit 1
  fi

  # Keep only the name ":latest": a prune never takes the last name of an
  # image in use, but it does take one of two.
  docker rmi "$repository:$tag" >/dev/null 2>&1 || true
fi
echo "Deployed $tag"
