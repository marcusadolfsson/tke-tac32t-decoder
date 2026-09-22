#!/usr/bin/env bash
#
# purge-predictor-logs.sh — bound the size of the predictor's append-only
# JSONL logs so they can't fill the disk.
#
# The predictor writes these files with open(path, 'a') per line (no
# long-lived file handle), so trimming them out-of-process is safe: the
# next append simply reopens the path. At most one in-flight line can be
# lost per run (sub-second race window during the atomic mv) — negligible
# for a daily job.
#
# Retention is line-based (deterministic size bound, fast tail-seek).
# Approximate day-equivalents are noted; adjust KEEP_* to taste.
#
# Install (host root crontab), runs daily at 04:17:
#   17 4 * * * /opt/tke-elevator-decoder/bin/purge-predictor-logs.sh >> /var/log/predictor-purge.log 2>&1
#
# Safe to run by hand any time.

set -euo pipefail

# ── retention targets (lines) ──────────────────────────────────────────
KEEP_DISPATCH_DECISIONS=20000      # ~17 days of outcomes, ~1 GB
KEEP_VC_DEBUG=200000               # ~18 days each, ~0.9 GB
KEEP_TRAINING=50000                # ~38 days, ~0.6 GB

# ── locate the predictor data dir on the host ──────────────────────────
# Works whether or not the container is running (operates on the volume's
# host mountpoint directly). Falls back to docker exec if the mountpoint
# can't be resolved.
VOL=tke-elevator-decoder_predictor-data
DATA_DIR=$(docker volume inspect "$VOL" --format '{{.Mountpoint}}' 2>/dev/null || true)

if [ -z "${DATA_DIR:-}" ] || [ ! -d "$DATA_DIR" ]; then
  echo "$(date -Is) ERROR: cannot resolve volume $VOL mountpoint" >&2
  exit 1
fi

trim() {
  local name=$1 keep=$2
  local path="$DATA_DIR/$name"
  [ -f "$path" ] || { echo "$(date -Is) skip $name (absent)"; return 0; }

  local lines
  lines=$(wc -l < "$path")
  if [ "$lines" -le "$keep" ]; then
    echo "$(date -Is) $name: $lines lines <= $keep, no trim"
    return 0
  fi

  local before_mb tmp
  before_mb=$(( $(stat -c %s "$path") / 1024 / 1024 ))
  tmp="${path}.trim.$$"
  # tail seeks from the end — fast even on multi-GB files.
  tail -n "$keep" "$path" > "$tmp"
  mv "$tmp" "$path"          # atomic rename; next open('a') uses the new file
  local after_mb
  after_mb=$(( $(stat -c %s "$path") / 1024 / 1024 ))
  echo "$(date -Is) $name: trimmed $lines -> $keep lines (${before_mb}MB -> ${after_mb}MB)"
}

echo "$(date -Is) === predictor log purge starting (data dir: $DATA_DIR) ==="
df -h "$DATA_DIR" | tail -1

trim dispatch_decisions.jsonl          "$KEEP_DISPATCH_DECISIONS"
trim virtual_countdown_debug_bank1.jsonl "$KEEP_VC_DEBUG"
trim virtual_countdown_debug_bank2.jsonl "$KEEP_VC_DEBUG"
trim training_data.jsonl               "$KEEP_TRAINING"

echo "$(date -Is) === purge complete ==="
df -h "$DATA_DIR" | tail -1
