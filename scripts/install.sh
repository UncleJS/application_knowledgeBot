#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat <<USAGE
Usage: scripts/install.sh [-h|--help]

Check prerequisites, create Podman secrets, pull/build images, install the Quadlet units
into $QUADLET_DIR and reload systemd (user). Safe to re-run.
Then run scripts/start.sh.
USAGE
}
[[ "${1:-}" =~ ^(-h|--help)$ ]] && { usage; exit 0; }
[[ $# -gt 0 ]] && { usage; die "unknown option: $1"; }

info "Checking prerequisites"
require_rootless_podman
require_user_systemd
[[ -e /dev/dri/renderD128 ]] || warn "/dev/dri/renderD128 not found: Ollama will run on CPU."
if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo no)" != "yes" ]]; then
  warn "lingering is off: services stop when you log out. Enable with: loginctl enable-linger $USER"
fi

info "Creating Podman secrets (existing ones are kept)"
NEW_ADMIN_PW=""
for s in "${SECRETS[@]}"; do
  if podman secret exists "$s"; then
    echo "  kept    $s"
    continue
  fi
  value="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)"
  printf '%s' "$value" | podman secret create --label "$PROJECT_LABEL" "$s" - >/dev/null
  echo "  created $s"
  [[ "$s" == kbot-admin-password ]] && NEW_ADMIN_PW="$value"
done

info "Pulling third-party images (recording the ones this repo pulls)"
mkdir -p "$STATE_DIR"
touch "$PULLED_LIST"
for img in "${THIRD_PARTY_IMAGES[@]}"; do
  if image_exists "$img"; then
    echo "  present $img"
  else
    podman pull "$img"
    grep -qxF "$img" "$PULLED_LIST" || echo "$img" >> "$PULLED_LIST"
  fi
done

"$SCRIPT_DIR/build.sh"

info "Installing Quadlet units into $QUADLET_DIR"
mkdir -p "$QUADLET_DIR"
for f in "$QUADLET_SRC"/*; do
  install -m 0644 "$f" "$QUADLET_DIR/"
  echo "  $(basename "$f")"
done
systemctl --user daemon-reload

echo
info "Installed at $(ts). Next: scripts/start.sh"
if [[ -n "$NEW_ADMIN_PW" ]]; then
  echo
  echo "  First admin login:  user 'admin'  password '$NEW_ADMIN_PW'"
  echo "  (shown once; change it under Account after signing in. To read it again:"
  echo "   podman secret inspect --showsecret --format '{{.SecretData}}' kbot-admin-password)"
fi
