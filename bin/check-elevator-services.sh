#!/usr/bin/env bash
# Check elevator decoder services for crash loops after a restart.
# Prints restart count, current status, recent error log lines, and last log
# write time for every elevator-* container.
set -uo pipefail

containers=(
  elevator-sniffer
  elevator-predictor
  elevator-datalogger
  elevator-analytics
  elevator-web
  elevator-web-dev
  elevator-settings-dev
  elevator-influxdb
)

for c in "${containers[@]}"; do
  if ! docker inspect "$c" >/dev/null 2>&1; then
    continue
  fi
  status=$(docker inspect "$c" --format '{{.State.Status}}')
  restarts=$(docker inspect "$c" --format '{{.RestartCount}}')
  started=$(docker inspect "$c" --format '{{.State.StartedAt}}')
  health=$(docker inspect "$c" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}n/a{{end}}')
  printf '%-26s status=%-9s restarts=%-3s health=%-10s started=%s\n' \
    "$c" "$status" "$restarts" "$health" "$started"
  errs=$(docker logs "$c" 2>&1 | grep -E 'Error|Exception|Traceback|CRITICAL' | tail -3)
  if [ -n "$errs" ]; then
    echo "  recent errors:"
    echo "$errs" | sed 's/^/    /'
  fi
done
