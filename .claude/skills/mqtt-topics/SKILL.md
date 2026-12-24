---
name: mqtt-topics
description: Use when adding, modifying, or reading MQTT topics published by the TKE elevator decoder — elevator/car{1-4}/status (motion, door, direction, is_independent_service, is_offline, stop_reason), elevator/car{N}/selections, elevator/bank{1,2}/halls/{up,down}, elevator/bank{N}/halls/pending, elevator/bank{N}/halls/served, elevator/bank{1,2}/virtual_countdown, elevator/bank{1,2}/predictions, elevator/bank{N}/floor/{N}/display (signage feed), elevator/car{N}/alert, elevator/feed_quality. Triggers when modifying sniffer/datalogger/predictor/signage_feed/web publishers or subscribers, or when checking what fields a downstream consumer expects.
---

# MQTT topic reference

Authoritative schema for every MQTT topic published by the TKE elevator decoder. Keep this in sync with the publishers in `elevator_sniffer.py`, `prediction/predictor.py`, and `prediction/signage_feed.py`.

## Car Status: `elevator/car{1-4}/status`

Published by sniffer on state change. Retained.

```json
{
  "floor": 15,
  "motion": "moving",
  "direction": "up",
  "door": "closed",
  "travel_direction": "up",
  "service_direction": "down",
  "display_direction": "up",
  "is_parking": false,
  "is_parked": false,
  "is_offline": false,
  "is_independent_service": false,
  "is_secure": true,
  "is_safe_mode": false,
  "is_maintenance": false,
  "is_watchdog": false,
  "is_fire_recall": false,
  "is_firefighter": false,
  "stop_reason": null
}
```

**`is_parking` vs `is_parked`:** distinct fields covering different phases of the parking lifecycle.

| Field | True when | False when |
|---|---|---|
| `is_parking` | Car is actively repositioning toward a parking floor (door_locked + no service direction at start, then held through moving/slowing/leveling/aligning) | Car has fully stopped (`motion=="stopped"`), or controller assigned a service direction mid-maneuver |
| `is_parked` | Car just completed a parking maneuver and is stopped with door closed | Car departs (motion changes from stopped) OR door starts opening — floor doesn't matter |

`is_parking` and `is_parked` swap **atomically in the same packet** — the moment `motion` reaches `stopped` with door closed, `is_parking` flips False and `is_parked` flips True. There's no transitional gap where both are False (an earlier version cleared `is_parking` at the first deceleration packet, which caused UI flicker through the `leveling` / `aligning` phases).

`is_parking | is_parked` = True for the entire span from the start of the maneuver through the parked steady state. Use that compound query if you want to treat parking as a single phase.

Implemented across `decoder.py` (`update_parking_state` clears `parking_status` only on `motion=="stopped"`) and `elevator_sniffer.py` (`was_parking` latch sets `is_parked=True` when `motion==stopped` and `door==closed` coincide).

**Direction fields:**

| Field | Source | Description |
|-------|--------|-------------|
| `direction` | Byte 8 (motion) | Physical motion direction. `null` when stopped. |
| `travel_direction` | Byte 9 upper nibble | Controller's committed travel direction. Can linger after stop. |
| `service_direction` | Byte 9 lower nibble | Which hall call direction car will serve. Changes 3-4 floors early. |
| `display_direction` | Derived | Best for UI arrows. See logic below. |

**`display_direction` logic** (computed in `elevator_sniffer.py`, persisted in `state.last_display_direction`):

| Condition | Value |
|-----------|-------|
| Moving (`direction` is set) | `direction` (physical motion) |
| Stopped, `service_direction` changed (including clearing to `"none"`) | `service_direction` (`"none"` maps to `null`) |
| Stopped, otherwise | Hold last direction |
| Transitional states | Hold last direction |
| Cold start (no held value) | Fall back to `service_direction` or `travel_direction` |

**Terminal floor filtering:** `service_direction` "down" at F1 and "up" at F42 are ignored before entering the override logic, so the held direction stays untouched. This prevents brief protocol flashes from showing impossible directions.

**Motion values:** `stopped`, `moving`, `slowing`, `leveling`, `aligning`, `door_locked`, `pre_depart`, `brake_release`, `offline`

**Door values:** `closed`, `opening`, `open`, `closing`, `unknown`

**`is_offline` semantics:** set when the sniffer hasn't received **any** packet of any type from that car for `STALE_TIMEOUT_SECONDS` (180 s, see `decoder.py`). Liveness tracks every packet type, not just Type 0x22 motion. See the *Liveness across data streams* section in `decoder-dev/CLAUDE.md` for which packet types keep flowing on a parked car and the protocol rationale.

**Primary state flags** — mutually exclusive, exactly one is True at any time. Derived from Type 0x1f byte[8] bits + freshness:

| Field | Source | True when |
|---|---|---|
| `is_offline` | No packets at all for `STALE_TIMEOUT_SECONDS` (180 s) | Network/sniffer outage. Overrides everything else. |
| `is_independent_service` | Type 0x1e byte[8] bit 3 set (canonical) | Car is in Independent Service (in-cabin key turned, or fire service / emergency power). Excludes the car from group dispatch. |
| `is_secure` | Type 0x1f byte[8] **bit 5 set** (`0x21`, `0x33`, `0x29` etc.) | Controller is operational. Watchdog overlay may also be set. |
| `is_safe_mode` | Type 0x1f byte[8] bit 5 cleared **AND** bit 4 cleared (`0x01`, `0x03`) | Controller-side safe mode / shutdown. |
| `is_maintenance` | Derived: NOT secure AND NOT safe AND NOT IS AND NOT offline | Catch-all. Includes HW VID F (Type 0x1f silent for `MAINTENANCE_TIMEOUT_SECONDS` = 240 s while other packets keep flowing) and any unknown bit pattern that doesn't match the positive states. |

**Fire service flags** — set *together with* `is_maintenance`, so consumers that only know the older flags still treat the car as out of service. Show these ahead of `is_maintenance`.

| Field | Source | True when |
|---|---|---|
| `is_fire_recall` | Type 0x1f byte[8] exactly `0x13` | Fire recall: car sent to the lobby, doors held open. |
| `is_firefighter` | Type 0x1f byte[8] exactly `0x12` | Car driven from inside during a recall. Inferred from one event, not confirmed by the manufacturer. |

**Overlay flag** — orthogonal to the primary state, can be True alongside Secure (most common case):

| Field | Source | True when |
|---|---|---|
| `is_watchdog` | Type 0x1f byte[8] **bit 3 set** (`0x29`, `0x2b` etc.) | FD WDOG fault-detection active. Car remains operational. |

Detection latencies:
- IS, Safe, Secure, Watchdog: ~8 s worst case (Type 0x1e / 0x1f cadence during active operation; up to ~125 s on deeply idle cars)
- Maintenance via Type 0x1f silence: ~240 s (with 60 s "other packets alive" gating to defer to offline check during pre-offline silence)
- Offline: 180 s

The earlier `is_service_mode` field (detected by emergence of packet types 0x21/0x24/0x3d/0xb8) was retired because those types turned out to fire occasionally during normal Secure operation, causing false positives. `is_maintenance` replaces it with the cleaner bit-level + freshness rule above.

## Selections: `elevator/car{1-4}/selections`

Published by sniffer. Array of active floor numbers (includes pending).

```json
[1, 15, 28]
```

## Hall Calls: `elevator/bank{1,2}/halls/{up,down}`

Active hall calls for a bank/direction. Published as object with floors array and timestamp.

```json
{"floors": [7, 12, 33], "timestamp": 1707855600.123}
```

## Pending Hall Calls: `elevator/bank{1,2}/halls/pending`

Calls that TKE cleared but the sniffer is holding for up to 10s waiting for door open.

```json
[{"floor": 7, "direction": "up"}]
```

## Served Hall Calls: `elevator/bank{1,2}/halls/served`

One-shot event when a hall call is served (door open) or times out. Not retained.

```json
{"floor": 7, "direction": "up", "car": 2, "reason": "door_open"}
```

`reason` values: `door_open`, `door_open_immediate`, `timeout`.

## Predictions: `elevator/bank{1,2}/predictions`

Active hall call predictions. Array, empty `[]` when no calls.

```json
[{
  "floor": 12,
  "direction": "down",
  "predicted_car": 2,
  "eta_seconds": 34.5,
  "confidence": 0.8,
  "timestamp": 1707855600.123,
  "reason": "ETA 34.5s (12 floors, 2 stops)",
  "window": 4
}]
```

`window`: Prediction window in seconds since hall call detected (0, 2, 4, 6, 8, 10). Later windows have more information and are generally more accurate.

## Quick Access ETAs: `elevator/bank{1,2}/virtual_countdown`

Ambient + real ETAs for all building floors (1-42, skipping 13). Published every 1s and on state change.

```json
[{
  "floor": 3,
  "direction": "down",
  "seconds": 8,
  "type": "hall_call",
  "car": 2,
  "confidence": 0.8,
  "alert": null
}]
```

`type`: `"ambient"` (no real call, car is `null`) or `"hall_call"` (real call, includes `car` and `confidence`).

## Car Alerts: `elevator/car{1-4}/alert`

Published by predictor. Empty string clears.

```json
{
  "type": "new_stop",
  "floor": 15,
  "message": "New stop on Floor 15",
  "timestamp": 1707855600.123,
  "car_id": 2
}
```

## Feed Quality: `elevator/feed_quality`

Published every 30s by sniffer. Retained. Tracks floor skips per car over a 5-minute rolling window to detect degraded packet feed (e.g., USB adapter dropping data).

A floor skip is detected when a car jumps more than 2 floors between motion packets. A car is marked `degraded` if `max_skip > 5` or `skip_events > 5` within the window.

```json
{
  "timestamp": 1707855600.123,
  "window_seconds": 300,
  "degraded": false,
  "cars": {
    "car1": {
      "skip_events": 0,
      "total_floors_skipped": 0,
      "max_skip": 0,
      "degraded": false
    }
  }
}
```

## Signage Display: `elevator/bank{1,2}/floor/{N}/display`

Published by `signage_feed.py` (runs in predictor container). Retained. Pre-built per-floor payload combining car states, countdowns, predictions, and feed quality. Updates on any input change. 82 topics (41 floors x 2 banks).

```json
{
  "cars": {
    "car1": {
      "floor": 15, "motion": "moving", "direction": "up", "door": "closed",
      "display_direction": "up", "display_speed": 3.2, "service_direction": "up",
      "selections": [20, 31]
    }
  },
  "estimated_wait": {
    "up": {"seconds": 12, "alert": null},
    "down": {"seconds": 45, "alert": null}
  },
  "predicted_hall_calls": [],
  "feed_degraded": false
}
```

`estimated_wait`: Keyed by direction. F1 only has `"up"`, F42 only has `"down"`, other floors have both. `predicted_hall_calls`: Array of active hall call predictions for this floor (empty when no hall call).
