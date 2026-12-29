#!/bin/sh
# Writes Alertmanager's configuration from the ALERT_* settings and starts it. A half-configured
# receiver stops the container instead of dropping alerts silently.
set -eu
umask 077
config="${ALERT_CONFIG_FILE:-/tmp/alertmanager.yml}"

die() {
  echo "alertmanager.sh: ERROR: $*" >&2
  exit 1
}
q() { # a YAML string in single quotes
  printf "'%s'" "$(printf %s "$1" | sed "s/'/''/g")"
}

for value in "${ALERT_WEBHOOK_URL:-}" "${ALERT_HEARTBEAT_URL:-}" "${ALERT_EMAIL_TO:-}" "${ALERT_EMAIL_FROM:-}" \
  "${ALERT_SMTP_HOST:-}" "${ALERT_SMTP_USER:-}" "${ALERT_SMTP_PASSWORD:-}"; do
  case "$value" in *'
'*) die "a setting contains a line break" ;; esac
done
email="${ALERT_EMAIL_TO:-}${ALERT_EMAIL_FROM:-}${ALERT_SMTP_HOST:-}${ALERT_SMTP_USER:-}${ALERT_SMTP_PASSWORD:-}"
if [ -n "$email" ]; then
  if [ -z "${ALERT_EMAIL_TO:-}" ] || [ -z "${ALERT_EMAIL_FROM:-}" ] || [ -z "${ALERT_SMTP_HOST:-}" ]; then
    die "email needs ALERT_EMAIL_TO, ALERT_EMAIL_FROM and ALERT_SMTP_HOST"
  fi
  if [ -n "${ALERT_SMTP_USER:-}" ] && [ -z "${ALERT_SMTP_PASSWORD:-}" ]; then die "ALERT_SMTP_PASSWORD is missing"; fi
  if [ -z "${ALERT_SMTP_USER:-}" ] && [ -n "${ALERT_SMTP_PASSWORD:-}" ]; then die "ALERT_SMTP_USER is missing"; fi
fi

{
  cat <<'YAML'
route:
  receiver: operator
  group_by: [alertname]
  group_wait: 15s
  group_interval: 2m
  repeat_interval: 4h
  routes:
    - matchers: ['alertname="Watchdog"']
      receiver: heartbeat
      group_wait: 0s
      group_interval: 1m
      repeat_interval: 1m
    - matchers: ['severity="warning"']
      repeat_interval: 24h
    - matchers: ['severity="info"']
      repeat_interval: 7d
receivers:
  - name: heartbeat
YAML
  # The heartbeat means "alerts reach somebody", so without a receiver there is none.
  if [ -n "${ALERT_HEARTBEAT_URL:-}" ] && [ -n "${ALERT_WEBHOOK_URL:-}$email" ]; then
    printf '    webhook_configs:\n      - {send_resolved: false, url: %s}\n' "$(q "$ALERT_HEARTBEAT_URL")"
  fi
  echo "  - name: operator"
  if [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
    printf '    webhook_configs:\n      - {send_resolved: true, url: %s}\n' "$(q "$ALERT_WEBHOOK_URL")"
  fi
  if [ -n "$email" ]; then
    printf '    email_configs:\n      - send_resolved: true\n        to: %s\n        from: %s\n        smarthost: %s\n' \
      "$(q "$ALERT_EMAIL_TO")" "$(q "$ALERT_EMAIL_FROM")" "$(q "$ALERT_SMTP_HOST")"
    if [ -n "${ALERT_SMTP_USER:-}" ]; then
      printf '        auth_username: %s\n        auth_password: %s\n' "$(q "$ALERT_SMTP_USER")" "$(q "$ALERT_SMTP_PASSWORD")"
    fi
  fi
} >"$config"

if [ -z "${ALERT_WEBHOOK_URL:-}$email" ]; then
  echo "alertmanager.sh: WARNING: NO RECEIVER IS CONFIGURED. Nobody will be told about any alert." >&2
  echo "alertmanager.sh: WARNING: set ALERT_WEBHOOK_URL or ALERT_EMAIL_* in deploy/alerts/alerts.env" >&2
fi
if [ "${1:-}" = --config-only ]; then exit 0; fi
amtool check-config "$config" >/dev/null || die "Alertmanager refuses this configuration (reason above)"
exec alertmanager --config.file="$config" --storage.path=/alertmanager --data.retention=240h --cluster.listen-address=
