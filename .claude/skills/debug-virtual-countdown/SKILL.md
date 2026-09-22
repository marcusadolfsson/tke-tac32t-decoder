---
name: debug-virtual-countdown
description: Use when debugging the elevator predictor's Quick Access ETAs (the elevator/bank{1,2}/virtual_countdown MQTT topic) — jumpy or wrong ambient ETAs, anomalous countdown directions, signage feed (elevator/bank{N}/floor/{N}/display) timing issues, or when investigating virtual_countdown_debug_bank1.jsonl / virtual_countdown_debug_bank2.jsonl snapshot files inside the elevator-predictor container.
---

# Debugging Quick Access ETAs / virtual_countdown

> ⚠️ **NEVER truncate the debug logs without backing them up first.** Use the rotate script below — historical data is irreplaceable research material.

The predictor writes per-bank debug snapshots whenever it computes a virtual_countdown update. Use these to diagnose jumpy ETA behavior, missing entries, or wrong directions.

## Debug files (inside elevator-predictor container)

- `/data/predictor/virtual_countdown_debug_bank1.jsonl` (Bank 1: cars 1-3)
- `/data/predictor/virtual_countdown_debug_bank2.jsonl` (Bank 2: car 4)

Each line is one JSON object:

```json
{
  "timestamp": "ISO format",
  "bank": 1 or 2,
  "virtual_countdown": [
    {"floor": N, "direction": "up|down", "seconds": N, "car": N|null, "type": "ambient|hall_call", "alert": null|string}
  ],
  "elevator_states": {"car1": {"floor": N, "motion": "...", "direction": "...", "door": "..."}, ...}
}
```

## Viewing live snapshots

```bash
# Tail Bank 2 (Car 4) live, pretty-printed
docker exec elevator-predictor tail -f /data/predictor/virtual_countdown_debug_bank2.jsonl | jq .

# Filter to a specific floor + direction
docker exec elevator-predictor tail -100 /data/predictor/virtual_countdown_debug_bank2.jsonl | \
  jq 'select(.virtual_countdown[] | select(.floor == 1 and .direction == "up"))'

# Just the elevator_states snapshot at each entry
docker exec elevator-predictor tail -50 /data/predictor/virtual_countdown_debug_bank1.jsonl | \
  jq '{ts: .timestamp, cars: .elevator_states | to_entries | map({(.key): .value.floor}) | add}'
```

## Backing up + clearing the active files

When the active files get too big to scroll or you want a clean snapshot for an experiment:

```bash
./bin/rotate-virtual-countdown-debug.sh
```

That script copies the current files to timestamped siblings (e.g. `virtual_countdown_debug_bank1_20260205_090126.jsonl`) inside `/data/predictor/`, then truncates the active ones. **Never deletes** the timestamped backups.

## Things that usually cause jumpy ETAs

- Stale hall call state in `state.hall_call_bitmask` (since the dedupe was removed, this shouldn't happen — check anyway)
- Car flipping rapidly between motion states (slowing↔leveling) at deceleration
- Service direction changing 3-4 floors before a stop (deliberate, but can look wrong)
- A car going to `independent_service` mid-trip (should be excluded from predictions; check with `mosquitto_sub -t elevator/car{N}/status`)
- See `prediction/CLAUDE.md` for the predictor's ETA logic in detail.
