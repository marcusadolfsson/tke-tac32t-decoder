---
name: clear-prediction-data
description: Use when resetting elevator dispatch prediction stats — wiping dispatch_decisions.jsonl, learned_params.json, or training_data.jsonl in the elevator-predictor container, deleting InfluxDB measurements (dispatch_outcomes, dispatch_predictions, method_outcomes, prediction_accuracy, prediction_method_accuracy, prediction_window_accuracy, prediction, prediction_outcome), or starting predictor stats fresh after a scoring/algorithm change.
---

# Clear elevator dispatch prediction data

Resets prediction state across both the predictor's local files and the InfluxDB measurements consumed by the analytics dashboard.

## Run the bundled script

```bash
./bin/clear-prediction-data.sh
```

That does all three steps in order:

1. Wipes `/data/predictor/dispatch_decisions.jsonl`, `learned_params.json`, `training_data.jsonl` inside the elevator-predictor container.
2. Deletes the eight prediction-related InfluxDB measurements (full time range, 1970→2030).
3. Restarts `predictor` and `analytics` services with the dev compose flags.

## After it finishes

**Hard-refresh the browser** (Ctrl+Shift+R) to clear the web UI's cached prediction data. Without that, the dashboard will still show stale numbers from before the reset.

## When you should NOT use this

- Production prediction outcomes are research data — make sure you actually want to lose all of it.
- If you only need to reset *learned parameters* (e.g., re-train the timing learner), edit `predictor_defaults.json` instead and just restart the predictor.
- If you only need to clear the InfluxDB side, run just the loop in step 2 of the script.
