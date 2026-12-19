#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat <<USAGE
Usage: scripts/test.sh [--integration] [--eval] [--build] [-h|--help] [-- pytest args]

Run the test suite in a throwaway container from $TEST_IMAGE
(the test target of the Containerfile; the shipped image has no tests).
  --integration  run the integration tests inside the running kbot pod
                 (set KBOT_TEST_ADMIN_PASSWORD to also test login + chat)
  --eval         run the retrieval/answer eval (python -m eval.run) inside the running kbot pod;
                 the Markdown report goes to stdout (redirect it to keep it). With
                 '-- --out NAME' the NAME.md/NAME.json files are copied to eval/reports/
                 in the repo (git-ignored) after the run.
  --build        rebuild the test image first
USAGE
}
MODE=test BUILD=0 EXTRA=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --integration) MODE=test-integration ;;
    --eval) MODE=eval ;;
    --build) BUILD=1 ;;
    --) shift; EXTRA=("$@"); break ;;
    *) usage; die "unknown option: $1" ;;
  esac
  shift
done

require_rootless_podman
if (( BUILD )) || ! image_exists "$TEST_IMAGE"; then
  "$SCRIPT_DIR/build.sh" --test-image
fi
image_exists "$TEST_IMAGE" || die "test image missing; run scripts/build.sh --test-image"

NAME="$([[ $MODE == eval ]] && echo kbot-eval || echo kbot-test)"
ARGS=(--label "$PROJECT_LABEL" --name "$NAME" --replace)
OUT_NAME=""
if [[ "$MODE" == eval ]]; then
  # --out writes inside the container: point it at a fixed dir there, copy it out afterwards.
  for i in "${!EXTRA[@]}"; do
    case "${EXTRA[$i]}" in
      --out)
        [[ -n "${EXTRA[$((i + 1))]:-}" ]] || die "--out needs a file name"
        OUT_NAME="$(basename "${EXTRA[$((i + 1))]}")"; EXTRA[$((i + 1))]="/tmp/kbot-eval/$OUT_NAME" ;;
      --out=?*) OUT_NAME="$(basename "${EXTRA[$i]#--out=}")"; EXTRA[$i]="--out=/tmp/kbot-eval/$OUT_NAME" ;;
      --out=) die "--out needs a file name" ;;
    esac
  done
  # eval.run writes <stem>.md and <stem>.json (it drops a .md/.json or other suffix).
  OUT_NAME="${OUT_NAME%.md}"; OUT_NAME="${OUT_NAME%.json}"
  [[ "$OUT_NAME" == *.* ]] && OUT_NAME="${OUT_NAME%.*}"
  # Same DB secret and model env as quadlet/kbot-app.container (DB and Ollama on 127.0.0.1 in the pod).
  ARGS+=(--secret kbot-db-password -e KBOT_DB_PASSWORD_FILE=/run/secrets/kbot-db-password
         -e "KBOT_LLM_MODEL=$LLM_MODEL" -e "KBOT_EMBED_MODEL=$EMBED_MODEL")
fi
[[ -z "$OUT_NAME" ]] && ARGS+=(--rm)
if [[ "$MODE" != test ]]; then
  podman pod exists "$POD_NAME" || die "pod '$POD_NAME' is not running; run scripts/start.sh"
  ARGS+=(--pod "$POD_NAME" -e "KBOT_TEST_URL=http://127.0.0.1:$APP_PORT")
  [[ -n "${KBOT_TEST_ADMIN_PASSWORD:-}" ]] && ARGS+=(-e KBOT_TEST_ADMIN_PASSWORD)
else
  ARGS+=(--network none)
fi
if [[ -z "$OUT_NAME" ]]; then
  exec podman run "${ARGS[@]}" "$TEST_IMAGE" "$MODE" "${EXTRA[@]}"
fi
# Kept container: run, copy the report files out, then remove it (also on failure).
trap 'podman rm -f --ignore "$NAME" >/dev/null' EXIT
rc=0
podman run "${ARGS[@]}" "$TEST_IMAGE" "$MODE" "${EXTRA[@]}" || rc=$?
mkdir -p "$REPO_ROOT/eval/reports"
for ext in md json; do
  if podman cp "$NAME:/tmp/kbot-eval/$OUT_NAME.$ext" "$REPO_ROOT/eval/reports/$OUT_NAME.$ext" 2>/dev/null; then
    echo "  saved eval/reports/$OUT_NAME.$ext" >&2
  fi
done
exit "$rc"
