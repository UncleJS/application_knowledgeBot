#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat <<USAGE
Usage: scripts/start.sh [--no-pull] [--models "a b"] [--model x] [-h|--help]

Start the kbot pod (all services), make sure the models are pulled, and print the URLs.
  --no-pull        don't check/pull the Ollama models ($LLM_MODEL, $EMBED_MODEL)
  --models "a b"   also pull these extra Ollama models (space-separated, e.g. "qwen3.5:9b granite4.2:8b")
  --model x        same for a single model; repeatable
USAGE
}
PULL=1 EXTRA_MODELS=()
while [[ $# -gt 0 ]]; do
  arg="$1"
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --no-pull) PULL=0 ;;
    --models) [[ $# -ge 2 ]] || die "--models needs a value"; read -r -a _m <<< "$2"; EXTRA_MODELS+=("${_m[@]}"); shift ;;
    --model)  [[ $# -ge 2 ]] || die "--model needs a value"; EXTRA_MODELS+=("$2"); shift ;;
    *) usage; die "unknown option: $arg" ;;
  esac
  shift
done

require_user_systemd
[[ -f "$QUADLET_DIR/kbot.pod" ]] || die "not installed; run scripts/install.sh first."

info "Starting $POD_SERVICE"
systemctl --user start "$POD_SERVICE"

info "Waiting for Ollama"
for _ in $(seq 1 60); do
  podman exec kbot-ollama ollama list >/dev/null 2>&1 && break
  sleep 2
done
podman exec kbot-ollama ollama list >/dev/null 2>&1 || die "Ollama didn't come up: podman logs kbot-ollama"

if (( PULL )); then
  for m in "$EMBED_MODEL" "$LLM_MODEL" "${EXTRA_MODELS[@]}"; do
    if podman exec kbot-ollama ollama show "$m" >/dev/null 2>&1; then
      echo "  model present: $m"
    else
      info "Pulling model $m (one-off download, several GB for the LLM)"
      podman exec kbot-ollama ollama pull "$m" 2>&1 | tr "\r" "\n" | { grep -vE "^pulling [0-9a-f]+|verifying|^\s*$" || true; }
    fi
  done
fi

info "Waiting for the app"
for _ in $(seq 1 90); do
  curl -fsS "http://127.0.0.1:$APP_PORT/healthz" >/dev/null 2>&1 && break
  sleep 2
done
if curl -fsS "http://127.0.0.1:$APP_PORT/healthz" >/dev/null 2>&1; then
  echo
  info "Knowledge Bot is up ($(ts))"
  echo "  App:         http://localhost:$APP_PORT/"
  echo "  phpMyAdmin:  http://localhost:$PMA_PORT/   (localhost only; user 'kbot')"
else
  warn "app not healthy yet. Check: systemctl --user status kbot-app ; podman logs kbot-app"
  exit 1
fi
