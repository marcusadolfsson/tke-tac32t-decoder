# Elevator Dispatch Prediction System

Self-learning dispatch predictor for ThyssenKrupp TAC32T elevators.

## Overview

The predictor predicts which elevator will respond to hall calls and estimates arrival time. Primary method is ETA-first (lowest ETA wins). An experimental ML model exists but is disabled in the UI.

**ETA Calculation**: Uses a full-path approach (`calculate_full_path_eta`) that builds an ordered stop sequence from current position to target, then sums travel + dwell for each stop. This provides smooth, monotonically decreasing ETAs without the ±25-50s jumps that occurred with the previous fragmented logic.

## How It Works

1. **Hall call detected** (via MQTT from sniffer)
2. **Prediction made** using ETA-first (lowest estimated arrival time wins)
3. **Multi-window tracking** at 0s, 2s, 4s, 6s, 8s, 10s intervals
4. **Outcome recorded** when hall call clears and a car is stopped at that floor
5. **Accuracy tracked** per window, per bank

## Architecture

```
MQTT (hall calls, car states) --> predictor.py --> MQTT (predictions)
                                      |
                                InfluxTimingLoader
                                (per-car timing from InfluxDB)
                                      |
                                      v
                              InfluxDB (outcomes, accuracy)
                                      |
                                      v
                              /data/predictor/ (learned params, JSONL logs)
```

## Prediction Method: ETA-First with Commitment Tracking

```python
score = -ETA + adjustments  # Lowest ETA wins (score is negated ETA plus bonuses/penalties)
```

Each car's ETA is calculated using per-car timing data from InfluxDB. The car with the highest score (lowest adjusted ETA) is selected.

### ETA Calculation: Full-Path Approach

The ETA is calculated using `calculate_full_path_eta()`, which builds an ordered stop sequence and sums travel + dwell for each stop. This provides **smooth, monotonically decreasing ETAs** without jumps.

#### Algorithm

```
1. Check if already at target floor (slowing/stopped with matching svc_dir)
   → Return minimal ETA (0-2.6s depending on door state)

2. Build stop sequence via build_stop_sequence():
   - Collect stops: selections, same-dir hall calls, AND committed calls (as virtual hall calls)
   - Start from current floor, find stops in travel direction
   - Exclude target floor (it's the destination, not an intermediate stop)
   - Include current floor if slowing there with pending stop
   - Anticipate passenger destinations when stopped for hall call (via stop_reason)
   - Reverse direction when no more stops, continue until target reachable
   - Estimate passenger destinations for hall calls (DOWN→F1, UP→+12 floors)

3. Sum ETA components:
   - Current state: remaining dwell if door open, or decel time if slowing
   - For each stop: travel time + dwell (8.9s) + door close (1.0s)
   - For hall call stops: add passenger trip time to their destination
   - Final travel to target floor
   - Arrival time (door open ~0.6s)
```

#### Break Safety Principle in build_stop_sequence()

**CRITICAL**: Before any `break` in the path-building loop, verify no unvisited calls exist that should be visited first.

The loop has multiple early exit points for efficiency. Each must ensure the path is complete:

| Break Location | Trigger | Safety Check |
|----------------|---------|--------------|
| Target reachable in current dir | `next_stop is None`, target_dir matches | Implicit - already checked all same-dir candidates |
| Target reachable cross-dir | `next_stop is None`, target in current dir (any target_dir) | Implicit - no same-dir stops remain |
| Target reachable after reversal | Direction changed, target now reachable | Check `unvisited_up/down` between pos and target |
| Target via final travel | No reversal stops, target in opposite dir | Check `unvisited_*` calls that might need serving first |
| Target before next_stop | We have a next_stop, target comes first | Implicit - closest stop was found |

**Pattern for adding new breaks:** Always ask "Are there unvisited calls between current position and target that should be visited first?" If yes, add a check before the break.

#### Commitment Tracking

The predictor tracks `active_predictions` — each represents a car's commitment to serve a hall call. When calculating ETA for a new call, committed calls are passed to `build_stop_sequence()` as virtual hall calls, automatically incorporating them into the stop sequence.

**How commitments are retrieved:** `get_committed_calls_with_remaining_eta()` returns each commitment with:
- **floor, direction**: The committed hall call
- **remaining_eta**: Original ETA minus elapsed time since prediction

**Global re-evaluation**: When a new hall call arrives (windows 0-4), `reassign_all_predictions()` runs greedy assignment — repeatedly pick the (call, car) pair with lowest ETA, adding each assignment to that car's commitments for subsequent iterations. After reassignment, `learning.pending` is synced so `get_committed_calls_with_remaining_eta()` sees the new car immediately.

#### Excluding Other Cars' Assignments

When calculating ETA during greedy assignment, calls already assigned to OTHER cars must be excluded from the path. Otherwise, a car's ETA would incorrectly include stops that another car will serve.

**Parameters:**
- `committed_calls`: Calls THIS car is committed to (added as virtual hall calls)
- `exclude_calls`: Calls assigned to OTHER cars (removed from hall call sets)

**Example (F5300C):** F11 DOWN with F33/F34 DOWN also active
- Iteration 1: Car 3 assigned to F34 DOWN (lowest ETA)
- Iteration 2: Evaluating Car 2 for F11 DOWN
  - Without exclude_calls: Path = F1→F34→F11 (56 floors) ✗
  - With exclude_calls=[F34]: Path = F1→F11 (10 floors) ✓

This ensures each car's ETA reflects only the calls it will actually serve.

#### Travel Time Model

```
travel_time = accel_overhead + (floors × linear_speed)
```

- `accel_overhead` (~2.9s): Fixed acceleration/deceleration time
- `linear_speed` (~0.89s/floor): Cruising speed per floor
- Learned per-car from InfluxDB trip data

#### Passenger Destination Estimation

When a car picks up a hall call passenger (or is anticipated to via `stop_reason`), we estimate their destination:
- **DOWN passengers** → F1 (lobby)
- **UP passengers** → current floor + 12 floors (or F42 terminal)

The passenger trip time and dwell at their destination are added to the ETA.

#### Key Edge Cases

| Scenario | Handling |
|----------|----------|
| At target floor, slowing | Return ~2.6s (finish stopping + door open) |
| At target floor, door open | Return 0s |
| Selection at target floor | Don't count as intermediate stop |
| Slowing at intermediate floor | Include as first stop with full dwell |
| Hall call passenger going to target | No extra dwell at destination |
| Stopped for hall call, no selection yet | Anticipate passenger destination (DOWN→F1, UP→+12) via stop_reason |
| Committed call on the way | Included in stop sequence automatically (no double-counting) |
| Door retry sequence | Maintain dwell estimate (see below) |
| Dwell timer expired, still stopped | Set door_detail={time:0} to prevent stop loop re-adding full dwell |
| Selection + hall call at same floor | Hall call takes priority (includes passenger destination estimation) |
| Passenger boarded, no selection yet | When door closed + stopped + no selections, trust stop_reason - passenger is on board waiting to press button |

#### Door Retry Sequence Handling

The elevator sometimes has door "retry" sequences where `opening→closed` transitions occur without reaching the `open` state. This happens due to door obstructions, leveling adjustments, or protocol noise. The pattern is:

```
closed→opening → opening→closed → closed→opening → opening→open (normal)
```

**Problem:** Without handling, ETA drops during retry sequences when door appears "closed" but is actually still in the opening process.

**Solution:** Track `door_opening_at` timestamp. In `calculate_full_path_eta`, when door="closed" but `door_opening_at` is set, estimate remaining dwell:
- `door_opening_at` set: door started opening but never reached "open" (retry sequence)
- Formula: `remaining = max(close_time, full_cycle - elapsed)` — smooth countdown
- When `elapsed >= full_cycle`: set `door_detail = {time: 0, door_state: "dwell_expired"}` so the stop loop defers instead of re-adding full dwell. Without this, a +12s jump occurs when the timer expires.

**Note:** The decoder now holds "open" state through ambiguous 0x00 bytes (which mean "stopped/idle", not "door closed"). Door only transitions to "closing" via explicit close signals (0x09/0x0A) or when the car starts moving. This means `door_opened_at` fallback is less critical — doors correctly report "open" throughout the dwell period.

#### Slowing/Stopping Door State Handling

When a car is slowing/stopped at a floor in the stop sequence with door still closed, the stop loop counts full dwell (avg_dwell + door_close_time). When the door opens, the door handler takes over with remaining dwell, and the stop loop defers (`door_detail is not None`). This gives smooth ETA transitions:

1. **Slowing/stopped with door=closed** → Stop loop counts full dwell (~14.5s)
2. **Door opens** → Door handler counts remaining dwell, stop loop defers
3. **Transition** → ~0-1s difference (negligible)

For **unexpected stops** (not in path), only the door handler adds dwell. The ETA jump is legitimate new information — an alert is shown ("New stop on Floor X") explaining the delay.

**Door handler role**: The door handler provides the dwell TIMER (remaining dwell countdown when door is open) and handles unexpected stops. For planned stops, the stop sequence provides the initial dwell estimate until the door handler takes over.

### Scoring Adjustments

After base score (-ETA), these adjustments are applied:

| Adjustment | Value | Condition |
|------------|-------|-----------|
| Load penalty | -2.0/selection | More selections = more passengers |
| Moving bonus | +3.0 | Already moving toward call in correct direction |
| Idle at floor bonus | +5.0 | Stopped at call floor, can serve immediately |
| Parking queue bonus | +4.0 / +1.0 | First/second in F1 parking queue for UP calls |
| Dispatch start bonus | +10.0 | Just started moving toward call with svc_dir set (no prior selections) |
| Committed svc_dir bonus | +5.0 | Stopped (door dwell) with svc_dir matching call direction |
| Dispatch response memory | +10.0 | Car started moving after hall call (was idle at W0, moving at W2/4) |
| Sole selection | +5.0 | Only in-cabin selection is call floor |
| Detour penalty | -1.0/selection (flat) | Stop would delay existing passengers. Scaled formula was tried but reverted — replay showed it cost 46 dispatch picks on a 7-day Bank-1 slice. |
| Call age bonus | +0.5/sec | After 10s wait, fairness boost |

### Path-builder additions for ambient ETA realism

`build_stop_sequence()` adds three synthetic stop types beyond the base hall_call/selection set, all aimed at ambient-ETA accuracy. Real hall_call ETAs benefit too because the same path-builder runs for both:

| Stop type | Trigger | Cost added | Why |
|---|---|---|---|
| `parking` | `is_parking == True` AND parking_dest is in current direction (heuristic: floor ≤5 → 1, ≤20 → 10, else → 31) | Travel + standard dwell | Parking-bound moving cars used to look free for unrelated calls. Without the stop, ambient F35/up could pick a car descending to F1-park as 30s away when the real ETA was 230s+. Parking is provisional — `decoder.py:677` flips `is_parking` False the moment the controller sets a service direction, so the stop disappears within ~500ms if the car is re-tasked. |
| `reversal` | `next_stop is None`, no opposite-direction call exists as a reversal anchor, AND `pos == elevator.floor` AND car is in motion | ~6s dwell (default) | A moving car flipping direction with no committed reversal point used to incur zero cost — looked identical to a stationary car. Captures decel + turnaround. Gated on `pos == elevator.floor` so a parking stop that already moved `pos` doesn't get a second reversal charge. |
| Pending hall calls | A floor in `state.pending_hall_calls_*` (TKE cleared the bit ~1 floor before arrival; sniffer holds for 10s). Unioned into `hall_calls_up/down` at top of `build_stop_sequence`. | Same as a regular hall_call stop | Prevents the "ETA snaps shorter then jumps back" pattern: cleared call drops out of the path while car is still slowing, predictor briefly forgets the dwell, then the door opens and the dwell snaps back in. Predictor subscribes to `elevator/bank{N}/halls/pending`. |

### Ambient ETA calibration (display-only)

Raw ambient ETAs are systematically optimistic — the path-builder can't anticipate hall calls that surface during the horizon. `_calibrated_ambient_eta()` applies a per-bucket multiplier in `update_and_publish_virtual_countdowns` to ambient predictions only (not real `hall_call` predictions, which have their own scoring + outcome tracking).

Multipliers live in `predictor_defaults.json` under `ambient_calibration.buckets` and are tunable without code changes:

| Raw ETA | Multiplier | Source |
|---|---:|---|
| < 30s | 1.3× | Median measured gap +9s |
| 30 – 60s | 1.7× | Median measured gap +41s |
| 60 – 90s | 2.0× | Median measured gap +96s |
| ≥ 90s | 1.5× | Taper — past 90s the absolute optimism shrinks proportionally |

Re-tune after any change to the path-builder or scoring by comparing ambient ETAs in the `virtual_countdown_debug_bank{N}.jsonl` snapshots against actual arrivals. Goal is median gap under +15s for the < 60s bucket. These multipliers were measured at the test site only; expect different values elsewhere.

### Stickiness (Prediction Stability)

To prevent "flapping" between close predictions:
- New winner must be **15% better** (in ETA terms) OR at least **3 seconds** faster
- Scales with distance: ETA 10s needs 3s advantage, ETA 50s needs 7.5s advantage
- **Bypassed by dispatch signals**: When the challenger has `dispatch_signal_bonus`, `dispatch_start_bonus`, `committed_svc_dir_bonus`, or `dispatch_response_memory`, stickiness is bypassed — TKE has visibly committed that car, removing the uncertainty stickiness protects against
- **Fleet dispatch exception**: `dispatch_start_bonus` and `dispatch_response_memory` bypass is blocked when 2+ **same-direction** hall calls are active (552F28). Car just started moving, but with multiple pending calls in the same direction we can't tell which call it's serving. `dispatch_signal_bonus` (at call floor) and `committed_svc_dir_bonus` (stopped with matching svc_dir) are exempt — those are definitive regardless of fleet size.
- **Bypassed on commitment loss**: When the existing predicted car's `svc_dir` drops from an active direction to `none` or changes to a different direction between windows, stickiness is bypassed — TKE de-committed or re-committed that car

### Instability Penalty (Confidence)

Confidence is penalized when the prediction has flapped between cars across windows. This prevents high confidence on unstable predictions (e.g., 7EADF7: 14 car swaps but 0.9 confidence).

- Counts car changes across previous `window_predictions`
- **Threshold at 2**: One change is normal (dispatch signal, early correction). Penalty starts at 2+ changes.
- **Penalty**: `min(0.30, (changes - 1) * 0.05)` — floor at 0.50 confidence
- **Exempt at 1.0**: Physical certainties (arriving, door open, single bank) are unaffected
- **Only after window 0**: First window has no history to compare

| Changes | Penalty | 0.80 becomes |
|---------|---------|--------------|
| 0-1     | 0       | 0.80         |
| 2       | -0.05   | 0.75         |
| 3       | -0.10   | 0.70         |
| 4       | -0.15   | 0.65         |
| 5       | -0.20   | 0.60         |
| 6       | -0.25   | 0.55         |
| 7+      | -0.30   | 0.50 (floor) |

### Tie-Breakers

When scores are within 3 seconds:
1. **Arriving at floor** — car slowing/leveling near call floor
2. **Fewer selections** — less loaded car
3. **Already moving** — prefer moving over idle
4. **Parking queue position** — for F1 UP calls

### Slowing Override

When a car is slowing at the call floor with matching service_direction, override the prediction to that car. This is the strongest signal that TKE has dispatched it.

## Per-Car Timing (InfluxTimingLoader)

The `InfluxTimingLoader` class queries InfluxDB every 5 minutes for per-car timing data:

| Metric | InfluxDB Source | Default |
|--------|----------------|---------|
| Linear travel model | `trip` data via linear regression | accel=2.88s, speed=0.894s/floor |
| Startup delay | `startup_delay.delay` | 1.5s |
| Aligning time | `state_duration` where state=aligning | 1.5s |
| Door locked time | `state_duration` where state=door_locked | 2.5s |
| Avg dwell time | `state_duration` where state=stopped (P60, 3-60s filter) | 12.0s |
| Deceleration time | `state_duration` where state=slowing + leveling | 5.9s |

**Linear travel model**: `travel_time = accel_overhead + linear_speed × floors`. The `accel_overhead` (~2.88s) captures fixed acceleration/deceleration time, while `linear_speed` (~0.894s/floor) is the cruising component. Learned per-car via linear regression on trip data.

## ML Predictor (Disabled)

A LightGBM-based ML model exists in `ml_predictor.py` but is **disabled in the Analytics UI** (removed from method comparison cards and outcomes table). The backend code still exists but ML results are not displayed to users.

### Data Files

| File | Location | Purpose |
|------|----------|---------|
| `ml_predictor.py` | `prediction/` (source) | Training and inference code (disabled in UI) |
| `ml_model.pkl` | `/data/predictor/` | Trained LightGBM model |
| `training_data.jsonl` | `/data/predictor/` | Training samples (1s snapshots) |

## Per-Bank Learning

The system learns **separately for each bank**:

- **Bank 1**: Cars 1, 2, 3 - passenger elevators, floors 1-42 (no floor 13)
- **Bank 2**: Car 4 - single service elevator, floors 1-42 (no floor 13) - predictions trivial (100% accuracy)

## Data Files

| File | Location | Purpose |
|------|----------|---------|
| `predictor_defaults.json` | `prediction/` (source) | Static timing/scoring defaults |
| `ml_predictor.py` | `prediction/` (source) | ML training and inference (disabled in UI) |
| `test_serving_logic.py` | `prediction/` (source) | Serving logic test suite |
| `learned_params.json` | `/data/predictor/` | Persisted accuracy stats per bank |
| `dispatch_decisions.jsonl` | `/data/predictor/` | Every prediction with full state history + outcome |
| `training_data.jsonl` | `/data/predictor/` | Training data (1s snapshots) |
| `ml_model.pkl` | `/data/predictor/` | Trained LightGBM model (disabled in UI) |

## MQTT Topics

### Subscribed (input)
- `elevator/bank1/car{1,2,3}/status` - Car states
- `elevator/bank2/car4/status` - Car 4 state
- `elevator/bank1/hall_calls/{up,down}` - Bank 1 hall calls
- `elevator/bank2/hall_calls/{up,down}` - Bank 2 hall calls

### Published (output)
- `elevator/bank{1,2}/prediction` - Predictions with ETA and confidence

## InfluxDB Measurements

| Measurement | Tags | Fields |
|-------------|------|--------|
| `prediction_outcome` | bank, floor, direction | predicted_car, actual_car, predicted_eta, actual_wait_time, correct |
| `prediction_accuracy` | bank | total_predictions, correct_predictions, accuracy_pct |
| `prediction` | bank, floor, direction | predicted_car, eta, confidence, reason, is_update |

## Key Code Sections

| Function | Purpose |
|----------|---------|
| `calculate_full_path_eta()` | Main ETA calculation - builds stop sequence, sums travel + dwell |
| `build_stop_sequence()` | Build ordered list of stops (selections, hall calls, committed calls) from current position to target |
| `calculate_eta()` | Thin wrapper that delegates to `calculate_full_path_eta()` |
| `score_car_eta()` | Score each car (base=-ETA, plus load/moving/parking/age adjustments) |
| `predict_dispatch()` | Main prediction logic with stickiness, tie-breakers, and slowing override |
| `_effective_travel_direction()` | Infer car's committed direction from motion/svc_dir/selections |
| `get_committed_calls_with_remaining_eta()` | Get car's committed hall calls (from active_predictions) to pass as virtual stops |
| `reassign_all_predictions()` | Global optimization via greedy assignment |
| `InfluxTimingLoader` | Per-car timing from InfluxDB (refreshes every 5 min) |
| `PredictionTracker.record_outcome()` | Record outcomes and track accuracy stats. Does NOT adapt scoring weights or most timing parameters — those are static in `predictor_defaults.json`. |
| `PredictionTracker.record_dwell()` | EMA-update `dwell_time_by_floor[F]` from one observed door-open cycle. Called from the door-close transition in `update_elevator`. α=0.1, drops outliers <3s and >60s. Persisted via `save_params()` (every 10 outcomes). The only parameter that adapts at runtime today. |
| `MLPredictor` | LightGBM-based ML predictor (disabled in UI) |

## Development

### View Logs
```bash
docker logs elevator-predictor -f
```

### Check Learned Parameters
```bash
docker exec elevator-predictor cat /data/predictor/learned_params.json | jq .
```

### Restart After Code Changes
```bash
# Dev mode (volume mounted)
docker compose -f docker-compose.yml -f docker-compose.dev.yml restart predictor

# Production (requires rebuild)
docker compose up -d --build predictor
```

## Testing

The `test_serving_logic.py` script validates single-elevator serving logic.

### Run Tests
```bash
docker cp prediction/test_serving_logic.py elevator-predictor:/app/ && \
docker exec elevator-predictor python3 /app/test_serving_logic.py
```

## Ambiguous State Handling

Sometimes car state is ambiguous - `svc_dir` is set but we can't see why. This happens when:
- `svc_dir` lingers from a previous run that just completed
- Car is stopping for a selection (floor button) not visible in hall call data
- Call was just pressed and hasn't propagated to our snapshot yet

### Slowing Direction Bonus Logic

When a car is slowing with `svc_dir` opposite to the call direction:

```
IF has_competing (nearby calls in svc_dir):
    → No bonus (stopping for that call)
ELIF no calls at all in svc_dir direction:
    → No bonus (ambiguous state - can't confirm reversal)
ELSE (calls exist but none nearby):
    → +8 reversal imminent bonus (car at reversal point)
```

**Example (D6C4DD):** Car 1 at F9 slowing with `svc_dir=down`, but `hall_calls_down=[]`. Old logic gave +8 "reversal imminent" bonus assuming car would reverse. Fix: Don't give bonus when `svc_dir` is set but no visible calls exist - the state is ambiguous.

### Unexplained Dispatch Extension

When a car is moving with `svc_dir` matching travel direction but no visible destinations, extend the assumed reversal point to mid-floor (F25 for UP, F15 for DOWN). This provides a conservative ETA estimate when we can't determine where the car will actually stop.

### Bypass Risk (Dynamic Threshold)

When a moving car is too close to a call floor, we assume "bypass risk" - the car may be going too fast to stop. The threshold is **dynamic based on measured speed**:

The predictor tracks `current_speed` (seconds per floor) by measuring time between floor changes:

| Measured Speed | Bypass Risk Floors | Description |
|---------------|-------------------|-------------|
| < 1.0 s/floor | 5 floors | Full cruising speed |
| 1.0-1.3 s/floor | 4 floors | Medium (accelerating/decelerating) |
| > 1.3 s/floor | 0 floors | Slow (floor-to-floor) - can stop anywhere |
| No measurement | 0 floors | Don't assume bypass without speed data |

Empirical analysis showed that 4 floors was borderline (prediction 14F77D: car at F6 moving DOWN at full speed bypassed F2 on the way to F1).

At the test site, cruising speed was ~0.88 s/floor, and the rare "true bypass" events (car passed a floor with an active hall call) all happened at cruising speed, sometimes only 1 floor ahead of the call. That supports the 5-floor threshold below 1.0 s/floor. These speeds are site-specific.

**Exclusion behavior:** When a car is at bypass risk, it's excluded from consideration with a -100 penalty (effectively removing it from the candidate pool). This is checked early in `score_car_eta()` before other adjustments. Previously (before 23FEAF fix), bypass only triggered a minor 1s detour penalty, leading to incorrect predictions.

**Quick Access ETA and bypass risk:** The ambient ETA (Quick Access) shows "if a hall call came in right now, how long until a car arrives?" This depends on bypass risk:

- **Car stopped at F2, F3 UP call** → Car WILL take it → ETA ~5s (correct)
- **Car moving slowly at F2 (accelerating, >1.3s/floor)** → Car CAN stop at F3 → ETA ~5s (correct)
- **Car moving fast at F2 (cruising, <1.0s/floor)** → Car CANNOT stop at F3 → ETA shows round-trip (~150s)

**Legitimate ETA jumps:** When a car accelerates past the bypass threshold, or passes a floor it could have served, the ETA will jump. This is correct behavior - it reflects the reality that the car can no longer serve that floor on this pass. The jump occurs at the moment bypass happens, not before.

**Speed measurement requirement:** Speed is measured from floor-to-floor travel time. The timing reference is set when the car starts moving (motion changes to "moving"), so speed is available on the first floor change. Until speed is measured, bypass risk defaults to 0 floors (conservative - assumes car can stop).

### Override Logic (Slowing/Stopped)

The override check triggers when a car is definitively serving the call. It now checks three conditions:

1. **Slowing with service_direction** - Car slowing at call floor with `svc_dir` matching call direction
2. **Stopped with service_direction** - Car stopped at call floor with `svc_dir` matching call direction
3. **Stopped with stop_reason** - Car stopped at call floor with `stop_reason.type == "hall_call"` matching floor/direction

**Example (F4B7AD):** Car 1 and Car 2 both at F1, both stopped. Car 2 has `stop_reason: {type: "hall_call", floor: 1, direction: "up"}`. Old logic predicted Car 1 (0.1s faster ETA). Fix: Check `stop_reason` for definitive dispatch signal.

### Final Window Capture

When a hall call is served, we capture a "final" window at outcome time. This:
- Records car states at the moment the door opens
- Checks if override would trigger at final state
- Helps debug fast calls where regular windows (0s, 2s, 4s...) miss state changes

For a call served in 1.2s, only window 0 executes before outcome. The final window captures the state at 1.2s, potentially showing `stop_reason` or `service_direction` that wasn't visible at window 0.

## Debugging Predictions

### Analyzing Prediction Errors

**Fetch prediction by ID:**
```bash
curl -s "http://localhost:4000/api/prediction-detail?id=<ID>" | jq .
```
The ID is derived from the timestamp: `format(int(timestamp * 1000), 'x')[-6:].upper()`

**Examine window-by-window state:**
```bash
curl -s "http://localhost:4000/api/prediction-detail?id=<ID>" | jq '.decision.window_predictions["0"]'
```

**Look for patterns:**
- When did prediction change? (`state_transitions.prediction_changes`)
- When did new hall calls appear? (compare `hall_calls` across windows)
- When did cars commit? (`state_transitions.cars_that_committed`)

**Common root causes:**
- Double-counting: Same call in both `stops` and `prior_commitment`
- Information lag: `svc_dir` set but no visible calls in that direction
- Wrong reversal point: Car committed to destination we can't see
- Phantom commitment: `prior_commit` for hall call not in `hall_calls_up/down`
- Passenger trip over-count: Target on-the-way during committed passenger's trip

### Historical Fixes Reference

Organized by category. Prediction IDs link to specific cases that motivated each fix.

#### ETA Calculation
| Issue | ID | Fix |
|-------|-----|-----|
| Target floor as stop | 3D5AF7 | Don't count target floor as intermediate stop |
| Slowing at intermediate | 432FF0 | Include current floor as first stop when slowing with pending stop |
| Slowing at target | 54392B | Recognize slowing at target as arrival (minimal ETA) |
| Anticipated passenger | 7BC3B6 | Use stop_reason to anticipate passenger destination before selection |
| Door closing full dwell | 851D89 | When door closing, dwell complete - only add close time |
| Passenger trip on-the-way | 265867 | Cap trip overhead when target is on passenger's path |
| Slowing false dwell | N/A | Don't add door cycle for "slowing" - build_stop_sequence handles planned stops |
| Bypass risk weak penalty | 23FEAF | Bypass risk now excludes car (-100 penalty) instead of minor detour penalty |
| Stopped with door closed | N/A | No door cycle needed - car can start moving immediately (door handlers cover open/opening/closing) |
| Departing from target | N/A | Car at target floor with motion="moving" is departing, not available - calculate full round trip ETA |
| Selection at target double-count | N/A | Selection at target floor shares door cycle with hall call - don't count as intermediate stop |
| Door retry dwell tracking | N/A | Track door_opening_at; when door="closed" but timestamp set (retry sequence), count remaining dwell. Decoder now holds "open" through ambiguous 0x00 bytes, so this mainly covers retry sequences where door never reaches "open". |
| Passenger waiting for input | 7ED67E7 | Trust stop_reason when door closed + stopped + no selections (passenger boarded but hasn't pressed button) |
| Ambient bypass in path | N/A | Check bypass risk in build_stop_sequence early breaks; if car can't stop at target, don't assume it's "on the way" |
| At-target with conflicting selections | N/A | Don't use "at target floor" shortcut if car has selections in opposite direction (e.g., at F3 with sel=[1] for F3 UP must go down first) |
| Selection shortcut ignoring hall calls | N/A | Removed "selection shortcut" that used simple travel when target was in selections — it only counted intermediate selections, completely ignoring same-direction hall calls (e.g., F21→F1 with sels=[1], halls_down=[7,16] showed 23s instead of 80s) |
| Cross-dir target unreachable loop | N/A | When target is in current travel direction but target_direction is opposite (e.g., going DOWN, target F1 UP is below), break immediately — no same-dir stops remain so car just continues to target. Previously caused 2 extra reversal iterations per path calculation. |
| Starting floor dwell gap | N/A | Stop loop skipped dwell at starting floor unconditionally, but door handler only counted dwell when door was actually open. Result: +15s jump at every door-open. Fix: only skip stop dwell when `door_detail is not None` (door handler active). |
| Closing dwell drop | N/A | When "open" cleared `door_opening_at` and door transitioned to "closing", handler fell through to normal close (1.25s) instead of remaining dwell. Fix: also check `door_opened_at` in closing handler. Now less likely with decoder holding "open" through 0x00 bytes. |
| Dwell timer expiry +12s jump | N/A | When door_opened_at/door_opening_at timer expires (elapsed >= full_cycle ~14.5s) but car is still stopped, door_detail was None → stop loop re-added full dwell (+12s). Fix: set door_detail={time:0, "dwell_expired"} so stop loop defers. |
| Hall call masked by selection | N/A | At current floor, selections were checked before hall calls in build_stop_sequence. When floor had both (e.g., sel=[1] + hc_up={1}), it was classified as selection — hall call passenger destination never estimated. Fix: check hall calls first; selection only used when no hall call exists. |
| Stale svc_dir ignoring stop_reason | 050EE3 | At-target stale svc_dir check only looked at hall_calls (empty after passenger boards). Car at F6 serving F6 DOWN with stop_reason confirming it → treated as stale → ETA 0.0 for F6 UP. Fix: also check stop_reason direction matches svc_dir before declaring stale. |
| Departing car at-target shortcut | N/A | At-target shortcut returned ~1.5s ETA for car at F1 with door=closing and selections=[15,20] — car is departing, not available. Fix: skip shortcut when car has selections and door is closing/locked; full path calculation handles round-trip ETA. |
| Ambient path inflated by other cars' calls | N/A | Ambient ETA included ALL active hall calls in each car's path. Car going UP from F5 got reversal point at F26 (highest DOWN call) even though another car was already serving F26 DOWN → 102s ETA instead of 37s. Fix: pass `exclude_calls` from active predictions so each car's path excludes calls assigned to other cars. |

#### Commitment Tracking
| Issue | ID | Fix |
|-------|-----|-----|
| Double-counting return path | 159627 | Filter commits on return path from prior_commitment |
| Beyond-target commits | FC31C4 | Skip commits served after target in same direction |
| Phantom commitment | 00826B | Verify committed calls still exist before counting |
| Opp-dir at terminal | 724327 | No penalty for same-dir calls on way to terminal commit |
| exclude_calls tuple mismatch | N/A | `other_cars_calls` compared 2-tuples against 4-tuples (always True) — car's own assignments leaked into exclude_calls. Fix: extract (floor, dir) from 4-tuples before comparison |
| Reassignment not synced to pending | N/A | After `reassign_all_predictions`, `learning.pending` still had old car — `get_committed_calls_with_remaining_eta()` returned stale commitments. Fix: sync latest window prediction in pending after reassignment |

#### Override & Dispatch
| Issue | ID | Fix |
|-------|-----|-----|
| Stopped with stop_reason | F4B7AD | Override to car with stop_reason matching hall call |
| Slowing at call floor | 4B9095 | Give bonus when at call floor even if travel opposite |
| Departing car at floor | 71A341 | Skip at_floor_bonus when door closing to leave |
| Departing car bonus generalized | N/A | `is_departing` only checked `stop_reason=selection` which never fires at F1 (stop_reason is always `hall_call`). Fix: detect departing as any car with selections + door closing/locked, regardless of stop_reason type. |
| Stale svc_dir at target floor | 0A47BD | At-target shortcut detects stale opposite svc_dir (no calls in that direction, no selections) and treats as matching |
| Sole selection at call floor | N/A | Bonus when car's only selection is the call floor |
| Door opening confidence | 2E4DDE | Rule 5 expanded: door "opening" treated same as "open"; at terminal floors (F1 UP, F42 DOWN) svc_dir ignored — only one direction possible |
| Fleet dispatch stickiness | 552F28 | `dispatch_start_bonus` doesn't bypass stickiness when 2+ same-direction hall calls active — car may be dispatched for a different call |
| dispatch_start_bonus cross-dir | N/A | `has_svc` only checked svc_dir was set, not that it matched call direction — car dispatched UP got bonus for DOWN calls. Fix: require `svc_dir == call_direction` |
| svc_dir direction change | N/A | Commitment loss only detected svc_dir→none, not svc_dir change (up→down). Fix: also treat direction change as de-commitment |
| Reassignment window too narrow | N/A | Reassignment only ran at windows 0-2 (4s). Calls arriving at 3-4s missed global optimization. Fix: extend to window 4 (8s total) |
| dispatch_start_bonus false positive | 52AB05 | Car with pre-existing selections got bonus — was moving for selections, not dispatched. Fix: guard with `not prev_selections` |
| Dispatch response memory | 52AB05 | Car dispatched for hall call went UP for F26 DOWN — svc_dir=up != call_dir=down, no bonus. Fix: track stopped→moving transitions at W2/4 as dispatch responders, +10 persistent bonus |

#### Bypass Risk
| Issue | ID | Fix |
|-------|-----|-----|
| Dynamic bypass risk | 14F77D | Use measured speed: <1.0→5fl, 1.0-1.3→4fl, >1.3→0fl |

#### Parking
| Issue | ID | Fix |
|-------|-----|-----|
| Parking away-direction | 709564 | 40% redirect discount for parking cars moving away |
| Parking on-path | CF5B18 | 85% discount when call is on path to parking |

## Known Limitations

1. **Bank 2 trivial**: Single car (Car 4) means predictions are always correct
2. **Parking behavior**: Cars heading to parking have no explicit destination in protocol; we infer from is_parking flag or lack of svc_dir/selections
3. **Startup delay approximation**: Measured time includes protocol reporting lag (~0.5s)
4. **Ambiguous svc_dir**: Sometimes `svc_dir` is set but no visible calls exist in that direction; we handle conservatively but can't know true intent
5. **TKE real-time reoptimization unknown**: We don't know how TKE handles new calls arriving while a car is already moving
6. **Stale predictions**: Two cleanup mechanisms prevent bad data from missed MQTT events:
   - **60-second threshold**: When a "new" hall call arrives at the same floor/direction as an existing prediction older than 60s, the old prediction is replaced (the previous outcome was missed)
   - **10-minute cleanup**: Predictions older than 10 minutes without an outcome are automatically removed

### TKE Reoptimization Behavior

When a new hall call arrives while a car is already dispatched, does TKE reoptimize?

**Scenario:**
```
T=0: F12 DOWN registered
     Car 2 at F10 starts UP toward F12

T=3: F14 DOWN registered (while Car 2 at F11, still moving UP)
```

**Empirical Analysis (test site, from `dispatch_decisions.jsonl`):**

| Metric | Result |
|--------|--------|
| Same-car clusters | **100% optimal order** |
| All clusters | 79% optimal |
| Timing impact | None - reoptimizes even with 10-15s gap |

**Conclusion: TKE DOES reoptimize in real-time.**

When one car serves multiple same-direction calls, it ALWAYS serves them in optimal order:
- DOWN calls: highest floor first (F28 before F19)
- UP calls: lowest floor first (F1 before F6)

Cases that appear as "registration order" are actually multi-car scenarios where different cars independently served the calls - not a reoptimization failure.

**Implication for predictor:** Our assumption in `reassign_all_predictions()` is correct. When calculating ETA for a new call, we correctly assume it will be served in optimal order relative to existing same-direction calls on that car's route.
