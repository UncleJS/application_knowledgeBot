#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() { echo "Usage: scripts/stop.sh [-h|--help]"; echo; echo "Stop the kbot pod and all its services."; }
[[ "${1:-}" =~ ^(-h|--help)$ ]] && { usage; exit 0; }
[[ $# -gt 0 ]] && { usage; die "unknown option: $1"; }

require_user_systemd
info "Stopping kbot services"
systemctl --user stop "${SERVICES[@]}" "$POD_SERVICE" 2>/dev/null || true
info "Stopped ($(ts))"
