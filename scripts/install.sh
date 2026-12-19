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
NEW_DB_SECRET=0
for s in "${SECRETS[@]}"; do
  if podman secret exists "$s"; then
    echo "  kept    $s"
    continue
  fi
  value="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)"
  printf '%s' "$value" | podman secret create --label "$PROJECT_LABEL" "$s" - >/dev/null
  echo "  created $s"
  [[ "$s" == kbot-admin-password ]] && NEW_ADMIN_PW="$value"
  if [[ "$s" == kbot-db-password || "$s" == kbot-db-root-password ]]; then
    NEW_DB_SECRET=1
    # Mark the resync as pending right away: if the pull or resync below fails (or the script is
    # interrupted), the next run still resyncs even though the secret now exists.
    if podman volume exists kbot-db-data; then
      mkdir -p "$STATE_DIR"; touch "$STATE_DIR/resync-pending"
    fi
  fi
  true
done

if { (( NEW_DB_SECRET )) || [[ -f "$STATE_DIR/resync-pending" ]]; } && podman volume exists kbot-db-data; then
  image_exists "$DB_IMAGE" || { podman pull "$DB_IMAGE"; mkdir -p "$STATE_DIR"; touch "$PULLED_LIST"; grep -qxF "$DB_IMAGE" "$PULLED_LIST" || echo "$DB_IMAGE" >> "$PULLED_LIST"; }
  resync_db_passwords
fi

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
  if podman volume exists kbot-db-data && (( NEW_DB_SECRET )); then
    warn "An existing database volume was kept: the admin password below only applies to a FRESH database."
    warn "Existing users keep their passwords (reset via the app, or purge with uninstall.sh --purge)."
  fi
  echo "  First admin login:  user 'admin'  password '$NEW_ADMIN_PW'"
  echo "  (shown once; change it under Account after signing in. To read it again:"
  echo "   podman secret inspect --showsecret --format '{{.SecretData}}' kbot-admin-password)"
fi
