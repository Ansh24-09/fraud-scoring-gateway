#!/usr/bin/env bash
# Start the gateway locally the way the benchmarks ran it.
set -euo pipefail
WORKERS=${WORKERS:-2}
export MODEL_THREADS=${MODEL_THREADS:-2}
export PROMETHEUS_MULTIPROC_DIR=${PROMETHEUS_MULTIPROC_DIR:-/tmp/fraud-prom}
rm -rf "$PROMETHEUS_MULTIPROC_DIR" && mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
exec uvicorn gateway.app:app --host 127.0.0.1 --port "${PORT:-8000}" --workers "$WORKERS" \
  --loop uvloop --http httptools --no-access-log --log-level warning
