#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
# Shared names for all lifecycle scripts. Source this file; don't run it.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

PROJECT_LABEL="io.kbot.project=knowledgebot"
PREFIX="kbot"
POD_NAME="kbot"
POD_SERVICE="kbot-pod.service"
SERVICES=(kbot-db.service kbot-ollama.service kbot-app.service kbot-worker.service kbot-phpmyadmin.service)
CONTAINERS=(kbot-app kbot-worker kbot-db kbot-ollama kbot-phpmyadmin)

APP_IMAGE="localhost/kbot-app:latest"
TEST_IMAGE="localhost/kbot-app:test"   # built with --target test (adds pytest, tests/, eval/)
DB_IMAGE="docker.io/library/mariadb:12.3.4"
BASE_IMAGE="docker.io/library/python:3.12-slim-bookworm"
THIRD_PARTY_IMAGES=(
  "$DB_IMAGE"
  "docker.io/ollama/ollama:0.40.24"
  "docker.io/library/phpmyadmin:5.2"
  "$BASE_IMAGE"
)

VOLUMES=(kbot-db-data kbot-ollama-models kbot-docs)
SECRETS=(kbot-db-root-password kbot-db-password kbot-session-key kbot-admin-password)

APP_PORT=10010
PMA_PORT=10011
LLM_MODEL="qwen3:8b"
EMBED_MODEL="bge-m3"

QUADLET_SRC="$REPO_ROOT/quadlet"
QUADLET_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"
STATE_DIR="$REPO_ROOT/.state"                 # git-ignored; lives in the repo only
PULLED_LIST="$STATE_DIR/pulled-images"        # third-party images this repo pulled
# Throwaway containers created by the helper scripts (removed by uninstall.sh).
THROWAWAY_CONTAINERS=(kbot-test kbot-eval kbot-lock kbot-db-resync)

info()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33mWARN:\033[0m %s\n' "$*" >&2; }
die()   { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
ts()    { date '+%Y-%m-%d %H:%M:%S'; }

image_exists() { podman image exists "$1"; }

require_rootless_podman() {
  command -v podman >/dev/null || die "podman is not installed."
  [[ "$(podman info --format '{{.Host.Security.Rootless}}')" == "true" ]] \
    || die "podman must run rootless (don't use sudo)."
}

require_user_systemd() {
  systemctl --user show-environment >/dev/null 2>&1 \
    || die "no systemd user session (systemctl --user doesn't work)."
}

# Re-sync the DB users' passwords inside an existing MariaDB data volume with the CURRENT
# Podman secrets. Needed when the secrets were recreated (after uninstall) but the kept
# volume still holds the old passwords. Runs a throwaway container (named volume, secrets
# mounted as files, nothing secret on the command line), with grant tables disabled and
# networking off on a private socket.
resync_db_passwords() {
  podman volume exists kbot-db-data || return 0
  # Any kbot-db container (running, or stopped but still holding the volume) must be gone.
  if [[ -n "$(podman ps -a -q --filter name='^kbot-db$')" ]]; then
    die "a kbot-db container exists; stop it (scripts/stop.sh) and remove it (podman rm kbot-db) before re-syncing DB passwords."
  fi
  info "Re-syncing DB passwords in volume kbot-db-data with the new secrets"
  podman rm -f --ignore kbot-db-resync >/dev/null   # stale one from an interrupted run
  local rc=0
  podman run --name kbot-db-resync --label "$PROJECT_LABEL" \
    --network none --entrypoint bash \
    -v kbot-db-data:/var/lib/mysql \
    --secret kbot-db-password --secret kbot-db-root-password \
    "$DB_IMAGE" -c '
set -euo pipefail
sock=/tmp/resync.sock
mariadbd --user=mysql --datadir=/var/lib/mysql --skip-grant-tables --skip-networking \
  --socket="$sock" >/tmp/resync.log 2>&1 &
pid=$!
for _ in $(seq 1 120); do mariadb-admin --socket="$sock" ping >/dev/null 2>&1 && break; sleep 1; done
mariadb-admin --socket="$sock" ping >/dev/null 2>&1 || { cat /tmp/resync.log; exit 1; }
app="$(cat /run/secrets/kbot-db-password)"
root="$(cat /run/secrets/kbot-db-root-password)"
mariadb --socket="$sock" <<SQL
FLUSH PRIVILEGES;
ALTER USER IF EXISTS '"'"'kbot'"'"'@'"'"'%'"'"' IDENTIFIED BY '"'"'$app'"'"';
ALTER USER IF EXISTS '"'"'kbot'"'"'@'"'"'localhost'"'"' IDENTIFIED BY '"'"'$app'"'"';
ALTER USER IF EXISTS '"'"'root'"'"'@'"'"'localhost'"'"' IDENTIFIED BY '"'"'$root'"'"';
ALTER USER IF EXISTS '"'"'root'"'"'@'"'"'%'"'"' IDENTIFIED BY '"'"'$root'"'"';
FLUSH PRIVILEGES;
SQL
# FLUSH PRIVILEGES re-enabled the grant tables, so an unauthenticated
# mariadb-admin shutdown would be refused. SIGTERM is a clean shutdown.
kill -TERM "$pid"
wait "$pid" || true
' >/dev/null 2>&1 || rc=$?
  if (( rc != 0 )); then
    warn "DB password re-sync failed (exit $rc); its log:"
    podman logs kbot-db-resync >&2 2>&1 || true
    podman rm -f --ignore kbot-db-resync >/dev/null
    mkdir -p "$STATE_DIR"; touch "$STATE_DIR/resync-pending"   # install.sh retries next run
    die "DB password re-sync failed (is the volume in use by another container?)."
  fi
  podman rm -f --ignore kbot-db-resync >/dev/null
  rm -f "$STATE_DIR/resync-pending"
  echo "  DB passwords re-synced"
}
