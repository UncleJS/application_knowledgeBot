#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() {
  cat <<USAGE
Usage: scripts/uninstall.sh [--purge] [--remove-quadlets] [-h|--help]

Stop kbot and remove its containers, pod, images (built + pulled by this repo, unless
another container still uses them), build cache, secrets and state files.

By default the data volumes and the installed Quadlet units are KEPT.
  --purge             also delete the volumes (database, models, uploaded documents)
  --remove-quadlets   also remove the units from $QUADLET_DIR and daemon-reload

'--purge --remove-quadlets' leaves no trace of the pod on this host (the repo checkout stays).
USAGE
}

PURGE=0 RM_UNITS=0
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --purge) PURGE=1 ;;
    --remove-quadlets) RM_UNITS=1 ;;
    *) usage; die "unknown option: $arg" ;;
  esac
done
require_rootless_podman

info "Stopping services"
systemctl --user stop "${SERVICES[@]}" "$POD_SERVICE" 2>/dev/null || true
for v in "${VOLUMES[@]}"; do systemctl --user stop "$v-volume.service" 2>/dev/null || true; done

info "Removing containers and pod"
for c in "${CONTAINERS[@]}" "${THROWAWAY_CONTAINERS[@]}"; do podman rm -f --ignore "$c" >/dev/null; done
podman ps -a -q --filter "label=$PROJECT_LABEL" | xargs -r podman rm -f >/dev/null
podman pod rm -f --ignore "$POD_NAME" >/dev/null

info "Removing images"
podman rmi -f --ignore "$APP_IMAGE" "$TEST_IMAGE" >/dev/null || true
# Intermediate/dangling layers of our builds carry the project label (set in the Containerfile).
podman images -a -q --filter "label=$PROJECT_LABEL" | sort -u | xargs -r podman rmi -f >/dev/null 2>&1 || true
podman image prune -f --filter "label=$PROJECT_LABEL" >/dev/null || true

KEPT_IN_USE=()   # pulled images we could not remove because something else still uses them
if [[ -f "$PULLED_LIST" ]]; then
  while IFS= read -r img; do
    [[ -z "$img" ]] && continue
    image_exists "$img" || continue
    if [[ -n "$(podman ps -a -q --filter "ancestor=$img")" ]]; then
      warn "kept $img: another container still uses it"
      KEPT_IN_USE+=("$img")
      continue
    fi
    if podman rmi "$img" >/dev/null 2>&1; then
      echo "  removed $img"
    else
      warn "kept $img: it is in use (e.g. as a base image of another image)"
      KEPT_IN_USE+=("$img")
    fi
  done < "$PULLED_LIST"
fi
for img in "${THIRD_PARTY_IMAGES[@]}"; do
  if image_exists "$img" && ! grep -qxF "$img" "$PULLED_LIST" 2>/dev/null; then
    echo "  kept $img: it was already on this host before install"
  fi
done

info "Removing secrets"
for s in "${SECRETS[@]}"; do podman secret rm "$s" >/dev/null 2>&1 && echo "  removed $s" || true; done

info "Resetting failed units"
systemctl --user reset-failed "${SERVICES[@]}" "$POD_SERVICE" \
  $(printf '%s-volume.service ' "${VOLUMES[@]}") 2>/dev/null || true

if (( PURGE )); then
  info "Purging volumes"
  for v in "${VOLUMES[@]}"; do podman volume rm -f "$v" >/dev/null 2>&1 && echo "  removed $v" || true; done
else
  echo "  kept volumes: ${VOLUMES[*]} (use --purge to delete them)"
fi

if (( RM_UNITS )); then
  info "Removing Quadlet units"
  for f in "$QUADLET_SRC"/*; do rm -f "$QUADLET_DIR/$(basename "$f")"; done
  systemctl --user daemon-reload
else
  echo "  kept Quadlet units in $QUADLET_DIR (use --remove-quadlets to delete them)"
fi

# ---------------------------------------------------------------- leftover check
info "Checking for leftovers"
LEFT=()
is_kept() { local k; for k in "${KEPT_IN_USE[@]}"; do [[ "$k" == "$1" ]] && return 0; done; return 1; }
if [[ -f "$PULLED_LIST" ]]; then
  while IFS= read -r img; do
    [[ -z "$img" ]] && continue
    image_exists "$img" || continue
    is_kept "$img" && continue
    if [[ -n "$(podman ps -a -q --filter "ancestor=$img")" ]]; then
      KEPT_IN_USE+=("$img")
    else
      LEFT+=("pulled image: $img")
    fi
  done < "$PULLED_LIST"
fi
# Images kept because other containers/images use them are reported, not counted as leftovers.
for img in "${KEPT_IN_USE[@]}"; do echo "  kept (in use): $img"; done
add() { [[ -n "$2" ]] && LEFT+=("$1: $(echo "$2" | tr '\n' ' ')"); return 0; }
add "containers" "$(podman ps -a --format '{{.Names}}' | grep -E "^${PREFIX}-" || true)"
add "containers (label)" "$(podman ps -a -q --filter "label=$PROJECT_LABEL")"
add "pods" "$(podman pod ls --format '{{.Name}}' | grep -xE "${POD_NAME}" || true)"
add "images" "$(podman images -a --format '{{.Repository}}:{{.Tag}}' --filter "label=$PROJECT_LABEL" | sort -u)"
add "images (kbot-app)" "$(podman images --format '{{.Repository}}' | grep -E 'kbot' || true)"
add "networks" "$(podman network ls --format '{{.Name}}' | grep -E "^${PREFIX}" || true)"
add "secrets" "$(podman secret ls --format '{{.Name}}' | grep -E "^${PREFIX}-" || true)"
if (( PURGE )); then
  add "volumes" "$(podman volume ls --format '{{.Name}}' | grep -E "^${PREFIX}-" || true)"
fi
if (( RM_UNITS )); then
  add "quadlet units" "$(ls "$QUADLET_DIR" 2>/dev/null | grep -E "^${PREFIX}[.-]" || true)"
fi

if (( ${#LEFT[@]} )); then
  warn "leftovers found:"
  printf '  - %s\n' "${LEFT[@]}" >&2
  echo "  (state kept in $STATE_DIR so a re-run can retry)" >&2
  exit 1
fi
rm -rf "$STATE_DIR"
if (( ${#KEPT_IN_USE[@]} )); then
  # Remember the pulled images we had to keep, so a later uninstall still removes them once
  # nothing uses them any more. Only this list stays; everything else in .state is gone.
  mkdir -p "$STATE_DIR"
  printf '%s\n' "${KEPT_IN_USE[@]}" | sort -u > "$PULLED_LIST"
  info "Clean apart from pulled images still in use (listed in $PULLED_LIST; checked at $(ts))"
else
  info "Clean: nothing from kbot remains (checked at $(ts))"
fi
