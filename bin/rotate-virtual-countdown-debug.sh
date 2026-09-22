#!/usr/bin/env bash
# Back up and truncate the predictor's virtual_countdown debug snapshots.
# Backups are kept inside the elevator-predictor container at /data/predictor/
# with a timestamp suffix, e.g. virtual_countdown_debug_bank1_20260205_090126.jsonl
#
# This script NEVER deletes existing backups — it only timestamps the current
# files and zeroes the active ones. Historical data is irreplaceable.
set -euo pipefail

ts=$(date +%Y%m%d_%H%M%S)
echo "rotating with timestamp ${ts}..."

docker exec elevator-predictor bash -c "
  set -e
  for bank in 1 2; do
    src=/data/predictor/virtual_countdown_debug_bank\${bank}.jsonl
    dst=/data/predictor/virtual_countdown_debug_bank\${bank}_${ts}.jsonl
    if [ -s \$src ]; then
      cp \$src \$dst
      truncate -s 0 \$src
      echo \"  bank\${bank}: backed up to \$(basename \$dst), truncated active\"
    else
      echo \"  bank\${bank}: empty or missing, skipped\"
    fi
  done
  echo
  echo 'current files in /data/predictor/:'
  ls -la /data/predictor/virtual_countdown_debug_*.jsonl
"
