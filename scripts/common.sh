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
BASE_IMAGE="docker.io/library/python:3.12-slim-bookworm"
THIRD_PARTY_IMAGES=(
  "docker.io/library/mariadb:12.3"
  "docker.io/ollama/ollama:0.40.14"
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
