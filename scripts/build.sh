#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat <<USAGE
Usage: scripts/build.sh [--no-cache] [-h|--help]

Build (or rebuild) the app/worker image $APP_IMAGE from the repo's Containerfile.
  --no-cache   rebuild every layer from scratch
USAGE
}

NO_CACHE=()
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --no-cache) NO_CACHE=(--no-cache) ;;
    *) usage; die "unknown option: $arg" ;;
  esac
done

require_rootless_podman

if ! image_exists "$BASE_IMAGE"; then
  info "Pulling base image $BASE_IMAGE"
  podman pull "$BASE_IMAGE"
  mkdir -p "$STATE_DIR"; grep -qxF "$BASE_IMAGE" "$PULLED_LIST" 2>/dev/null || echo "$BASE_IMAGE" >> "$PULLED_LIST"
fi

info "Building $APP_IMAGE (first build downloads ~2-3 GB of Python packages and models)"
podman build "${NO_CACHE[@]}" --label "$PROJECT_LABEL" -t "$APP_IMAGE" -f Containerfile .

# Drop dangling layers left by earlier builds of this image.
podman image prune -f --filter "label=$PROJECT_LABEL" >/dev/null || true
info "Built $APP_IMAGE at $(ts)"
