#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat <<USAGE
Usage: scripts/test.sh [--integration] [--build] [-h|--help] [-- pytest args]

Run the test suite in a throwaway container from $APP_IMAGE.
  --integration  run the integration tests inside the running kbot pod
                 (set KBOT_TEST_ADMIN_PASSWORD to also test login + chat)
  --build        rebuild the image first
USAGE
}
MODE=test BUILD=0 EXTRA=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --integration) MODE=test-integration ;;
    --build) BUILD=1 ;;
    --) shift; EXTRA=("$@"); break ;;
    *) usage; die "unknown option: $1" ;;
  esac
  shift
done

require_rootless_podman
(( BUILD )) && "$SCRIPT_DIR/build.sh"
image_exists "$APP_IMAGE" || die "image missing; run scripts/build.sh"

ARGS=(--rm --label "$PROJECT_LABEL" --name kbot-test --replace)
if [[ "$MODE" == test-integration ]]; then
  podman pod exists "$POD_NAME" || die "pod '$POD_NAME' is not running; run scripts/start.sh"
  ARGS+=(--pod "$POD_NAME" -e "KBOT_TEST_URL=http://127.0.0.1:$APP_PORT")
  [[ -n "${KBOT_TEST_ADMIN_PASSWORD:-}" ]] && ARGS+=(-e KBOT_TEST_ADMIN_PASSWORD)
else
  ARGS+=(--network none)
fi
podman run "${ARGS[@]}" "$APP_IMAGE" "$MODE" "${EXTRA[@]}"
