#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat <<USAGE
Usage: scripts/lock.sh [-h|--help]

Regenerate requirements.lock (fully pinned) from requirements.txt by
running pip-compile inside a throwaway $BASE_IMAGE container (CPU torch index).
No bind mounts: sources go in with 'podman cp', the result comes back with 'podman cp'.
The Containerfile uses requirements.lock when present.
USAGE
}
[[ "${1:-}" =~ ^(-h|--help)$ ]] && { usage; exit 0; }
[[ $# -gt 0 ]] && { usage; die "unknown option: $1"; }

require_rootless_podman
image_exists "$BASE_IMAGE" || {
  podman pull "$BASE_IMAGE"
  mkdir -p "$STATE_DIR"; touch "$PULLED_LIST"
  grep -qxF "$BASE_IMAGE" "$PULLED_LIST" || echo "$BASE_IMAGE" >> "$PULLED_LIST"
}

C=kbot-lock
cleanup() { podman rm -f --ignore "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup

info "Resolving dependencies (downloads metadata and wheels; can take several minutes)"
podman create --name "$C" --label "$PROJECT_LABEL" --workdir /tmp "$BASE_IMAGE" \
  bash -c 'pip install -q pip-tools && pip-compile --quiet --strip-extras \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    --output-file requirements.lock requirements.txt' >/dev/null
podman cp requirements.txt "$C:/tmp/requirements.txt"
podman start -a "$C"
podman cp "$C:/tmp/requirements.lock" "$REPO_ROOT/requirements.lock"
info "Wrote requirements.lock at $(ts). Rebuild with scripts/build.sh."
