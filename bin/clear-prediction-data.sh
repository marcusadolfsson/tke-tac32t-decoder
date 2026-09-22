#!/usr/bin/env bash
# Reset elevator dispatch prediction stats: wipe predictor local files, clear
# InfluxDB prediction measurements, restart predictor + analytics.
#
# Run from repo root. After this completes, do a hard browser refresh
# (Ctrl+Shift+R) to clear cached prediction data in the web UI.
set -euo pipefail

cd "$(dirname "$0")/.."

echo "1/3 wiping predictor local files..."
docker exec elevator-predictor rm -f \
  /data/predictor/dispatch_decisions.jsonl \
  /data/predictor/learned_params.json \
  /data/predictor/training_data.jsonl

echo "2/3 clearing InfluxDB prediction measurements..."
for m in dispatch_outcomes dispatch_predictions method_outcomes \
         prediction_accuracy prediction_method_accuracy \
         prediction_window_accuracy prediction prediction_outcome; do
  docker exec elevator-influxdb influx delete \
    --bucket elevator_data --org elevator \
    --start '1970-01-01T00:00:00Z' --stop '2030-01-01T00:00:00Z' \
    --predicate "_measurement=\"$m\""
done

echo "3/3 restarting predictor + analytics..."
docker compose -f docker-compose.yml -f docker-compose.dev.yml restart predictor analytics

echo
echo "Done. Hard-refresh the browser (Ctrl+Shift+R) to clear cached UI data."
