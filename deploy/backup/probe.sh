#!/bin/sh
# Every PROBE_INTERVAL_S, writes the few facts that no exporter gives us as node_exporter textfile metrics.
. "$(dirname "$0")/common.sh"

: "${TRAFFIC_EXPECTED_UTC:=always}" "${SPILL_DIR:=/spill}"

# always, never, or hours such as 6-22 (from 06:00 to 22:00 UTC; 22-6 crosses midnight).
traffic_expected() {
  hour="$(date -u +%H)"
  hour="${hour#0}"
  case "$TRAFFIC_EXPECTED_UTC" in
    always) echo 1 ;;
    never) echo 0 ;;
    *)
      from="${TRAFFIC_EXPECTED_UTC%-*}" to="${TRAFFIC_EXPECTED_UTC#*-}"
      if [ "$from" -le "$to" ]; then
        if [ "$hour" -ge "$from" ] && [ "$hour" -lt "$to" ]; then echo 1; else echo 0; fi
      elif [ "$hour" -ge "$from" ] || [ "$hour" -lt "$to" ]; then echo 1; else echo 0; fi
      ;;
  esac
}

size() { # total bytes of the files given; ones that don't exist count as 0
  total=0
  for f in "$@"; do
    if [ -f "$f" ]; then total=$((total + $(stat -c %s "$f" 2>/dev/null || echo 0))); fi
  done
  echo "$total"
}

probe() {
  # A real query, because a hanging Postgres still accepts connections. Not in the ledger's own
  # database, so that a restore can rename that one.
  if timeout 10 psql -XqAt -d postgres -c 'SELECT 1' >/dev/null; then up=1; else up=0; fi
  spill="$SPILL_DIR/ledger_spill.jsonl"
  {
    echo "# TYPE fraud_ops_postgres_up gauge"
    echo "fraud_ops_postgres_up $up"
    echo "# TYPE fraud_ops_traffic_expected gauge"
    echo "fraud_ops_traffic_expected $(traffic_expected)"
    echo "# TYPE fraud_ops_spill_waiting_bytes gauge"
    echo "fraud_ops_spill_waiting_bytes $(size "$spill" "$spill".claimed-*)"
    echo "# TYPE fraud_ops_spill_rejected_bytes gauge"
    echo "fraud_ops_spill_rejected_bytes $(size "$spill".rejected-*)"
  } | publish_metrics probe.prom
}

echo "$TRAFFIC_EXPECTED_UTC" | grep -Eqx 'always|never|([01]?[0-9]|2[0-4])-([01]?[0-9]|2[0-4])' ||
  die "TRAFFIC_EXPECTED_UTC must be always, never or hours like 6-22, not '$TRAFFIC_EXPECTED_UTC'"
if [ "${1:-}" = once ]; then
  probe
  exit
fi
while :; do
  probe
  sleep "${PROBE_INTERVAL_S:-15}"
done
