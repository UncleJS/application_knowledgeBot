#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
set -euo pipefail
cd /app

case "${1:-app}" in
  app)
    exec python -m app.serve ;;
  worker)
    exec python -m app.ingest.worker ;;
  test)
    shift; exec python -m pytest -m "not integration" "$@" ;;
  test-integration)
    shift; exec python -m pytest -m integration "$@" ;;
  eval)
    shift; exec python -m eval.run "$@" ;;
  *)
    exec "$@" ;;
esac
