#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

usage() { echo "Usage: scripts/restart.sh [start.sh options] [-h|--help]"; echo; echo "Stop, then start the kbot pod."; }
[[ "${1:-}" =~ ^(-h|--help)$ ]] && { usage; exit 0; }

"$SCRIPT_DIR/stop.sh"
"$SCRIPT_DIR/start.sh" "$@"
