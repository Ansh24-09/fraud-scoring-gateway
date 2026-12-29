#!/usr/bin/env bash
# Start the gateway locally the way the benchmarks ran it.
set -euo pipefail
WORKERS=${WORKERS:-2}
export MODEL_THREADS=${MODEL_THREADS:-2}
# The dataset is from January 2026, so the default age limit would refuse every event.
export MAX_EVENT_AGE_S=${MAX_EVENT_AGE_S:-off}
# No key needed locally (this binds 127.0.0.1 only), unless API_KEYS is set.
if [[ -z "${API_KEYS:-}" ]]; then
  export ALLOW_ANONYMOUS=${ALLOW_ANONYMOUS:-true}
fi
export PROMETHEUS_MULTIPROC_DIR=${PROMETHEUS_MULTIPROC_DIR:-/tmp/fraud-prom}
rm -rf "$PROMETHEUS_MULTIPROC_DIR" && mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
exec uvicorn gateway.app:app --host 127.0.0.1 --port "${PORT:-8000}" --workers "$WORKERS" \
  --loop uvloop --http httptools --no-access-log --log-level warning
