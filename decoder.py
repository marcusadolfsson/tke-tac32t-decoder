#!/usr/bin/env python3
"""
Elevator Protocol Decoder
=========================
Decodes ThyssenKrupp TAC32T elevator control packets.

This module provides pure decoding functions and state management,
separated from network capture and MQTT publishing concerns.

Protocol Details:
- CAR_STATUS format: b[0]=Car ID, b[1:5]=02 96 c8 XX, b[4]=type
  - Type 0x02: Floor selections (bitmask at b[8:N], bit=1 means SELECTED)
  - Type 0x22: Motion state (b[8]=motion, b[9]=direction/service, b[12]=internal floor)
- CONTROLLER format: b[0]=Car ID, b[1:4]=02 32 c8, b[4]=type
  - Type 0x06: Hall calls UP (physical floor bitmask in b[8:14])
  - Type 0x08: Hall calls DOWN (same encoding as UP)
- Floor encoding accounts for building's missing floor 13
- Internal floor -> Building floor: +1 if internal >= 13
"""

import time
from typing import Optional, Dict, Tuple, List, Set
from collections import defaultdict


# ═══════════════════════════════════════════════════════════════════════════
# Protocol Constants
# ═══════════════════════════════════════════════════════════════════════════

# Car ID mapping: byte[0] hex value -> car number
# 0x11-0x13 represent cars 1-3, 0x21 represents car 4
CAR_ID_MAP = {0x11: 1, 0x12: 2, 0x13: 3, 0x21: 4}

# Bank configuration
# Bank 1: Passenger elevators (Cars 1-3)
# Bank 2: Service elevator (Car 4)
BANKS = {
    1: {"name": "Passenger", "cars": [1, 2, 3]},
    2: {"name": "Service", "cars": [4]},
}

# Simple lookup: bank_id -> list of car_ids
CARS_IN_BANK = {1: [1, 2, 3], 2: [4]}

# Reverse lookup: car_id -> bank_id
CAR_TO_BANK = {
    1: 1, 2: 1, 3: 1,  # Cars 1-3 -> Bank 1 (Passenger)
    4: 2,              # Car 4 -> Bank 2 (Service)
}


def get_bank_for_car(car_id: int) -> Optional[int]:
    """Get bank ID for a given car."""
    return CAR_TO_BANK.get(car_id)


def get_bank_name(bank_id: int) -> str:
    """Get human-readable bank name."""
    return BANKS.get(bank_id, {}).get("name", f"Bank {bank_id}")

# Motion state mapping: byte[8] value -> (state, direction)
# The low bit indicates direction: odd=up, even=down
MOTION_MAP = {
    0x00: ("stopped", None),           # Elevator is stationary, no direction
    0x01: ("aligning", "up"),          # Final floor alignment, will go up
    0x02: ("aligning", "down"),        # Final floor alignment, will go down
    0x05: ("leveling", "up"),          # Fine positioning at floor, going up
    0x06: ("leveling", "down"),        # Fine positioning at floor, going down
    0x08: ("pre_depart", "down"),      # Pre-departure (rare, down only)
    0x09: ("door_locked", "up"),       # Doors locked, preparing departure up
    0x0A: ("door_locked", "down"),     # Doors locked, preparing departure down
    0x0D: ("brake_release", "up"),     # Never observed in capture — keep for safety
    0x0E: ("brake_release", "down"),   # Never observed in capture — keep for safety
    0x15: ("slowing", "up"),           # Decelerating while going up
    0x16: ("slowing", "down"),         # Decelerating while going down
    0x1D: ("moving", "up"),            # Moving at speed, going up
    0x1E: ("moving", "down"),          # Moving at speed, going down
    # Undocumented states (0x2x range) - primarily F1 lobby
    # Appear to be parking/idle states but meaning not fully understood
    # Treating as "stopped" to avoid confusing downstream code
    0x20: ("stopped", None),           # Undocumented - treating as stopped
    0x21: ("stopped", None),           # Undocumented - treating as stopped
    0x22: ("stopped", None),           # Undocumented - treating as stopped
    0x25: ("stopped", None),           # Undocumented - treating as stopped
    0x26: ("stopped", None),           # Undocumented - treating as stopped
}

# Valid door state transitions - used to prevent jumping states
VALID_DOOR_TRANSITIONS = {
    "unknown": ["closed", "opening", "open", "closing"],
    "closed": ["opening", "closed"],
    "opening": ["open", "opening", "closing"],
    "open": ["closing", "open"],
    "closing": ["closed", "closing", "opening"],
}

# Packet type signatures
CAR_STATUS_HEADER = bytes([0x02, 0x96, 0xc8])
CONTROLLER_HEADER = bytes([0x02, 0x32, 0xc8])
TYPE_02_HEADER = bytes([0x02, 0x96, 0xc8, 0x02])

# Timeout constants
DOOR_OPEN_TIMEOUT = 30  # seconds
STALE_TIMEOUT_SECONDS = 180  # No packets at all → mark offline
MAINTENANCE_TIMEOUT_SECONDS = 240  # No Type 0x1f for this long → mark maintenance.
# Type 0x1f cadence depends on activity level. Active/recently-active cars:
# ~8.4s median (p95 ~8.4s). Deeply idle cars (>10 min parked): cadence drops
# to ~125s (verified 2026-05-08 — Car 4 idle 12+ min showed flapping at
# 123-128s gaps). 240s gives safe margin for the deep-idle case while still
# catching genuine Type 0x1f suppression (HW VID F mode kept Type 0x1f
# silent indefinitely in test).
# Maintenance also gates on "other packets still arriving within timeout/2"
# in the watchdog — pre-offline silence defers to the offline check.
INDEPENDENT_SERVICE_TIMEOUT = 360  # (deprecated — IS now decoded from Type 0x1e)


# ═══════════════════════════════════════════════════════════════════════════
# State Tracking
# ═══════════════════════════════════════════════════════════════════════════

class ElevatorState:
    """
    Maintains state for all elevators.

    Separates state from decoding logic to allow for easier testing
    and potential multi-instance usage.
    """

    def __init__(self):
        # Door state tracking per car
        self.door_states: Dict[int, str] = defaultdict(lambda: "unknown")
        self.door_open_timestamps: Dict[int, float] = {}

        # Parking status per car - True while car is in parking movement
        self.parking_status: Dict[int, bool] = defaultdict(lambda: False)

        # Track previous motion state per car (for detecting parking arrival)
        self.prev_motion: Dict[int, str] = defaultdict(lambda: "unknown")

        # Hall call tracking: (bank, direction) -> set of floors
        self.hall_call_bitmask: Dict[tuple, set] = {}

        # Last time a hall call packet was received per (bank, direction)
        self.hall_call_last_seen: Dict[tuple, float] = {}

        # Pending hall calls: {(bank, floor, direction): {"cleared_at": timestamp}}
        # Holds calls that TKE cleared but we're waiting for door open confirmation
        self.pending_hall_calls: Dict[tuple, dict] = {}

        # Floor selection tracking per car
        self.floor_selection_state: Dict[int, set] = {}
        self.floor_selection_raw: Dict[int, bytes] = {}
        # Pending selections: (car_id, floor) -> {"cleared_at": timestamp}
        # Holds selections that TKE cleared until door opens at that floor
        self.pending_selections: Dict[tuple, dict] = {}

        # Last published state per car (for change detection)
        self.last_published_state: Dict[int, dict] = {}

        # Last packet timestamp per car (for stale detection)
        self.last_packet_time: Dict[int, float] = {}

        # Independent service detection: last Type 0x7c (floor lock) timestamp per car
        # Cars in independent service stop sending 0x7c (~11s normal interval)
        self.last_type7c_time: Dict[int, float] = {}
        self.independent_service: Dict[int, bool] = defaultdict(lambda: False)

        # Maintenance mode flag per car (placeholder — detection not yet implemented)
        self.maintenance: Dict[int, bool] = defaultdict(lambda: False)

        # Safe Mode flag per car. Derived from Type 0x1f byte[8] bit 5
        # (cleared = safe mode). Independent of independent_service; both
        # can be True simultaneously and are reported separately.
        self.safe_mode: Dict[int, bool] = defaultdict(lambda: False)

        # Primary state derived from Type 0x1f byte[8] bits + freshness.
        # Maintenance is the catch-all when Type 0x1f stops arriving entirely
        # (replaces the earlier brittle "is_service_mode" packet-type rule).
        # Watchdog (FD WDOG) overlays — bit 3 set in Type 0x1f, observed
        # co-occurring with Secure. Car still operational while watchdog set.
        self.is_secure: Dict[int, bool] = defaultdict(lambda: False)
        self.is_maintenance: Dict[int, bool] = defaultdict(lambda: False)
        self.is_watchdog: Dict[int, bool] = defaultdict(lambda: False)
        # Fire service, exact Type 0x1f byte[8] values (see FIRE_RECALL_BYTE8).
        # is_maintenance stays True alongside either flag, so consumers that
        # only know the older flags still treat the car as out of service.
        self.is_fire_recall: Dict[int, bool] = defaultdict(lambda: False)
        self.is_firefighter: Dict[int, bool] = defaultdict(lambda: False)
        self.last_type1f_time: Dict[int, float] = {}

        # is_parked state machine per car. Distinct from is_parking:
        #   is_parking = True while car is actively driving to a parking floor
        #     (door_locked + no service direction)
        #   is_parked  = True after a parking maneuver completed at a stop and
        #     the car is sitting idle there. Cleared on door open or departure.
        # was_parking is a transient flag set during the maneuver and consumed
        # when motion=stopped + door=closed → is_parked latches True.
        self.was_parking: Dict[int, bool] = defaultdict(lambda: False)
        self.is_parked: Dict[int, bool] = defaultdict(lambda: False)

        # Stop reason per car: why the car stopped at current floor
        # Format: {"type": "hall_call"|"selection", "direction": "up"|"down", "floor": int}
        # Cleared when car starts moving
        self.stop_reason: Dict[int, dict] = {}

        # Position marker tracking per car (bytes[14:15] from Type 0x22)
        self.position_marker: Dict[int, int] = {}  # car -> current marker value
        self.marker_history: Dict[int, List[Tuple[float, int]]] = defaultdict(list)  # car -> [(time, marker), ...] last 3

        # Speed tracking per car
        self.floor_speed: Dict[int, Optional[float]] = {}       # current s/floor from floor changes
        self.peak_floor_speed: Dict[int, Optional[float]] = {}  # fastest s/floor this journey
        self.speed_prev_floor: Dict[int, Optional[int]] = {}    # last floor for speed calc
        self.speed_prev_time: Dict[int, Optional[float]] = {}   # timestamp of last floor change
        self.speed_prev_motion: Dict[int, str] = {}             # previous motion for speed tracking (separate from parking)
        self.motion_changed_at: Dict[int, Optional[float]] = {} # when current motion state started
        self.accel_started_at: Dict[int, Optional[float]] = {}  # when acceleration began this journey

        # Display direction tracking per car (held through stops)
        self.last_display_direction: Dict[int, Optional[str]] = {}

        # Feed quality tracking per car
        self.feed_last_motion_time: Dict[int, float] = {}  # Last type 0x22 packet time
        self.feed_last_floor: Dict[int, int] = {}  # Last floor seen in motion packet
        self.feed_floor_skips: Dict[int, list] = defaultdict(list)  # Recent floor skips (timestamp, skip_count)
        self.feed_quality_window: float = 300.0  # 5-minute rolling window

    def reset(self):
        """Reset all state - useful for testing."""
        self.__init__()


# Global state instance (can be replaced for testing)
state = ElevatorState()


# ═══════════════════════════════════════════════════════════════════════════
# Floor Decoding
# ═══════════════════════════════════════════════════════════════════════════

def decode_floor(internal_floor: int) -> int:
    """
    Convert internal floor number to building floor number.

    The elevator uses internal numbering (1-41) but building skips floor 13:
    - Internal 1-12 → Building 1-12
    - Internal 13+ → Building 14+ (add 1)

    Args:
        internal_floor: Internal floor value from byte[12] of Type 0x22 packet

    Returns:
        Building floor number (1-42, skipping 13)
    """
    return internal_floor + 1 if internal_floor >= 13 else internal_floor


def physical_to_building(physical: int) -> int:
    """
    Convert physical floor number to building floor number.

    The elevator uses physical floor numbering internally (1, 2, 3, ... 41),
    but the building skips floor 13. So:
    - Physical 1-12 = Building 1-12
    - Physical 13+ = Building 14+ (add 1)

    Args:
        physical: Physical floor number from hall call bitmask

    Returns:
        Actual building floor number
    """
    return physical if physical < 13 else physical + 1


# ═══════════════════════════════════════════════════════════════════════════
# Car ID Decoding
# ═══════════════════════════════════════════════════════════════════════════

def decode_car_id(byte0: int) -> Optional[int]:
    """
    Translate car ID byte to integer car number.

    Args:
        byte0: First byte of packet (car identifier)

    Returns:
        Car number (1-4) or None if unrecognized
    """
    return CAR_ID_MAP.get(byte0)


# ═══════════════════════════════════════════════════════════════════════════
# Motion State Decoding
# ═══════════════════════════════════════════════════════════════════════════

def decode_motion_state(motion_byte: int) -> Tuple[str, Optional[str]]:
    """
    Decode motion state and direction from byte[8].

    Direction is derived from the motion byte's odd/even pattern:
    - Odd values (0x01, 0x05, 0x09, ...) = 'up'
    - Even values (0x02, 0x06, 0x0a, ...) = 'down'
    - 0x00 = None (stopped, no direction)

    This is different from Travel Direction (byte[9] upper nibble).

    Args:
        motion_byte: Value from byte[8] of Type 0x22 packet

    Returns:
        Tuple of (motion_state, direction) e.g. ("moving", "up")
        Returns ("unknown", None) if byte value not recognized
    """
    return MOTION_MAP.get(motion_byte, ("unknown", None))


# ═══════════════════════════════════════════════════════════════════════════
# Door Status Decoding
# ═══════════════════════════════════════════════════════════════════════════

def decode_door_status(byte8: int, byte9: int) -> str:
    """
    Decode door status from Type 0x22 packet byte8 (motion state).

    Door state is inferred ONLY from byte[8]. byte[9] is travel/service
    direction - NOT door state (kept as param for API compatibility).

    Per protocol docs: "Door state is inferred from motion states
    (0x01/0x02 = opening, 0x09/0x0a = closing). There is no direct
    door open/closed byte."

    The "open" state is NOT directly decodable - it's tracked by
    smooth_door_transition() state machine:
      - opening → stopped = door is now "open"
      - closing → stopped = door is now "closed"

    Args:
        byte8: Motion state byte (data[8])
        byte9: Direction/service byte (data[9]) - NOT used for door state

    Returns:
        "closed", "opening", "closing", "unknown", or None (transitional)
        ("open" is only returned by smooth_door_transition state machine)
    """
    # Aligning motion states (final floor alignment — not a door indicator)
    if byte8 in [0x01, 0x02]:
        return "opening"

    # Door locked motion states (doors locked, preparing departure)
    if byte8 in [0x09, 0x0A]:
        return "closing"

    # Leveling - car is aligning at floor, door typically opening
    if byte8 in [0x05, 0x06]:
        return "opening"

    # Stopped (0x00) - door could be open or closed
    # Return "closed" as default; smooth_door_transition() will convert to
    # "open" if we came from "opening" state
    if byte8 == 0x00:
        return "closed"

    # Moving states (0x09/0x0A door_locked, 0x0D/0x0E brake_release, 0x15/0x16 slowing, 0x1D/0x1E moving)
    # Door must be closed when car is moving
    if byte8 in [0x0D, 0x0E, 0x15, 0x16, 0x1D, 0x1E]:
        return "closed"

    # Pre-depart (0x08) - brief transitional state before departure.
    # Doors already locked per Type 0x20. Return None so the state
    # machine ignores it and keeps the current state.
    if byte8 == 0x08:
        return None

    # Parking/parked states (0x2x range) - car parked with door closed
    if byte8 in [0x20, 0x21, 0x22, 0x25, 0x26]:
        return "closed"

    return "unknown"


def smooth_door_transition(car_id: int, detected_state, motion: str = None) -> str:
    """
    State machine for door status tracking.

    Since the protocol has no "door open" byte, we track it here:
      - opening → stopped (detected as "closed") = door is now "open"
      - closing → stopped (detected as "closed") = door stays "closed"
      - opening → moving (detected as "closed") = door closed (abort/lag)

    Also prevents invalid jumps like "open" -> "closed" by inserting
    the intermediate state (e.g., "closing").

    Args:
        car_id: Elevator car ID
        detected_state: Door state detected from current packet
        motion: Motion state from byte8 (optional, for moving detection)

    Returns:
        The appropriate door state (may be intermediate if jump detected)
    """
    prev_state = state.door_states[car_id]

    # If car is moving, door MUST be closed (can't move with door open)
    # This handles lag cases like opening → moving (skipped stopped)
    moving_states = ("moving", "slowing", "brake_release")
    if motion in moving_states:
        state.door_states[car_id] = "closed"
        return "closed"

    # None means transitional byte (e.g., 0x08 pre_depart) — ignore it,
    # keep current state
    if detected_state is None:
        return prev_state

    # If no change or unknown previous state, accept detected state
    if prev_state == detected_state or prev_state == "unknown":
        state.door_states[car_id] = detected_state
        return detected_state

    # Check if this is a valid transition
    valid_next = VALID_DOOR_TRANSITIONS.get(prev_state, [])
    if detected_state in valid_next:
        state.door_states[car_id] = detected_state
        return detected_state

    # Invalid transition detected - insert intermediate state or infer correct state
    if prev_state == "open" and detected_state == "closed":
        # byte 0x00 is ambiguous ("stopped") — when door is already open,
        # stay open. Door only closes via explicit close signal (0x09/0x0A)
        # or when car starts moving (handled by moving_states check above).
        return "open"

    if prev_state == "closed" and detected_state == "open":
        state.door_states[car_id] = "opening"
        return "opening"

    # opening → stopped (byte8=0x00 returns "closed") should become "open"
    # Door finished opening, now resting open
    if prev_state == "opening" and detected_state == "closed":
        state.door_states[car_id] = "open"
        return "open"


    # closing → stopped (byte8=0x00 returns "closed") is valid (door closed)
    # Already handled by valid_next check above

    # For other cases, accept the detected state
    state.door_states[car_id] = detected_state
    return detected_state


# ═══════════════════════════════════════════════════════════════════════════
# Type 0x20 Door State Decoding (Authoritative Source)
# ═══════════════════════════════════════════════════════════════════════════

# Type 0x20 byte[8] → door state mapping
# This is the reception display's dedicated door/motion byte with full lifecycle visibility.
# Door cycle: 0x9a→0x99→0x11→0x01→0x21→0x60→0x62→0x22→0x02→0x12→0x98
TYPE_0x20_DOOR_MAP = {
    0x11: "opening",
    0x01: "open",      # early dwell
    0x21: "open",      # mid dwell
    0x60: "open",      # main dwell
    0x62: "closing",   # pre-close warning = start of close sequence
    # 0x22: "closing", # close initiated - ambiguous, omitted for now
    0x02: "closing",
    0x12: "closed",    # ready to depart
    0x98: "closed",    # idle/parked
    0x18: "closed",    # transitional idle (parking floors)
    0x99: "closed",    # slowing/leveling (door not yet open)
    0x9a: "closed",    # moving
}


def decode_type0x20_door(payload: bytes) -> Optional[dict]:
    """
    Decode door state from Type 0x20 packet byte[8].

    Type 0x20 provides a dedicated door/motion status byte with 12 distinct
    values covering the full door lifecycle — even while Type 0x22 reports
    a single "stopped" state. This is what the reception display uses.

    Also decodes byte[10]: 0x1a = at floor, 0x9a = in transit.

    Args:
        payload: Raw packet bytes (CAR_STATUS format, type 0x20)

    Returns:
        Dict with car_id, door, raw_byte8, at_floor — or None if invalid.
    """
    if len(payload) < 12:
        return None
    if payload[1:5] != b'\x02\x96\xc8\x20':
        return None

    car_id = decode_car_id(payload[0])
    if car_id is None:
        return None

    byte8 = payload[8]
    door = TYPE_0x20_DOOR_MAP.get(byte8, None)
    at_floor = (payload[10] == 0x1a) if len(payload) > 10 else None

    return {
        'car_id': car_id,
        'door': door,
        'raw_byte8': byte8,
        'at_floor': at_floor,
    }


# Fire service values of Type 0x1f byte[8], seen during a live fire recall.
# Matched exactly: bit 4 alone is also set in 0x15 (independent service).
FIRE_RECALL_BYTE8 = 0x13   # recalled to the lobby, doors held open
FIREFIGHTER_BYTE8 = 0x12   # driven from inside the car during a recall (inferred)


def decode_type0x1f_state(payload: bytes) -> Optional[dict]:
    """
    Decode car state from Type 0x1f (extended status) byte[8].

    Three independent semantic bits in byte[8] encode the operational state:

    - bit 5 (0x20) — "Secure operational". Set during normal operation
      (byte[8] = 0x21 idle, 0x33 transient activity). Cleared in Safe Mode
      and in Independent Service.
    - bit 4 (0x10) — "Independent Service" (Type 0x1f's view; Type 0x1e
      byte[8] bit 3 is the canonical IS marker we already decode). When IS
      is engaged byte[8] = 0x15 (bits 0, 2, 4 set; bit 5 cleared).
    - bit 3 (0x08) — "Watchdog / FD WDOG active". Observed only with bit 5
      also set (byte[8] = 0x29). Car remains operational; this is an overlay
      flag, not a primary state.

    Observed values to date:
      0x21 (00100001) — Secure idle
      0x33 (00110011) — Secure with transient activity
      0x29 (00101001) — Secure + Watchdog (FD WDOG)
      0x15 (00010101) — Independent Service
      0x01 (00000001) — Safe Mode
      0x03 (00000011) — Safe Mode sub-state
      0x13 (00010011) — Fire recall
      0x12 (00010010) — Firefighter control from inside the car (inferred)
      0x22 (00100010) — ~1 s step from fire recall back to 0x21
      0x29 confirmed during a captured FD WDOG window 2026-05-05.

    Returns:
        Dict with car_id, raw_byte8, and bit-derived flags:
          safe_mode      — bit 5 cleared AND bit 4 cleared (true Safe, not IS)
          secure         — bit 5 set (operational; covers Secure + Watchdog)
          watchdog       — bit 3 set (FD WDOG / fault-detection running)
          fire_recall    — byte[8] is exactly 0x13
          firefighter    — byte[8] is exactly 0x12
          is_in_is_b8    — bit 4 set (Type 0x1f-side IS indicator; cross-checks
                           the canonical Type 0x1e bit 3 detection)
        Or None if not a Type 0x1f packet.
    """
    if len(payload) < 9:
        return None
    if payload[1:5] != b'\x02\x96\xc8\x1f':
        return None
    car_id = decode_car_id(payload[0])
    if car_id is None:
        return None
    b8 = payload[8]
    bit5 = bool((b8 >> 5) & 1)
    bit4 = bool((b8 >> 4) & 1)
    bit3 = bool((b8 >> 3) & 1)
    return {
        'car_id': car_id,
        'raw_byte8': b8,
        'safe_mode': (not bit5) and (not bit4),
        'secure': bit5,
        'watchdog': bit3,
        'fire_recall': b8 == FIRE_RECALL_BYTE8,
        'firefighter': b8 == FIREFIGHTER_BYTE8,
        'is_in_is_b8': bit4,
    }


# Backwards-compat alias for code that imports the old name. Returns the
# legacy 3-key dict (car_id, safe_mode, raw_byte8). Prefer
# decode_type0x1f_state() for new callers.
def decode_type0x1f_safe_mode(payload: bytes) -> Optional[dict]:
    result = decode_type0x1f_state(payload)
    if result is None:
        return None
    return {
        'car_id': result['car_id'],
        'safe_mode': result['safe_mode'],
        'raw_byte8': result['raw_byte8'],
    }


def decode_type0x1e_independent_service(payload: bytes) -> Optional[dict]:
    """
    Decode Independent Service flag from Type 0x1e (status ack) packet.

    Bit 3 (0x08) of byte[8] indicates whether the car is in Independent
    Service mode. Confirmed by physical key-toggle test on Car 4 across
    two cycles: bit transitions consistently preceded the keyboard mark
    by 1-4 seconds (human reaction time = transitions track the physical
    key, not the keyboard).

    Byte[8] of Type 0x1e takes values 0x10 (not IS) or 0x18 (IS) — only
    bit 3 toggles; bit 4 is always set.

    Args:
        payload: Raw packet bytes (CAR_STATUS format, type 0x1e)

    Returns:
        Dict with car_id, independent_service (bool), raw_byte8 — or None.
    """
    if len(payload) < 9:
        return None
    if payload[1:5] != b'\x02\x96\xc8\x1e':
        return None
    car_id = decode_car_id(payload[0])
    if car_id is None:
        return None
    return {
        'car_id': car_id,
        'independent_service': bool((payload[8] >> 3) & 1),
        'raw_byte8': payload[8],
    }


def update_door_from_type0x20(car_id: int, door_state: str) -> str:
    """
    Update door state directly from Type 0x20 packet (authoritative source).

    Bypasses the Type 0x22 inference state machine entirely.

    Args:
        car_id: Car number (1-4)
        door_state: Door state string from decode_type0x20_door()

    Returns:
        The door state that was set.
    """
    if door_state is not None:
        state.door_states[car_id] = door_state
    return door_state


# ═══════════════════════════════════════════════════════════════════════════
# Parking Status Decoding
# ═══════════════════════════════════════════════════════════════════════════

def decode_parking_status(byte8: int, byte9: int) -> bool:
    """
    Detect parking START (repositioning without responding to any call).

    Parking is indicated by door_closing motion (0x09 or 0x0A) combined
    with byte[9] = 0x80 (no service direction). Validated 98% accurate.

    Args:
        byte8: Motion state byte (data[8])
        byte9: Direction/service byte (data[9])

    Returns:
        True if elevator is about to park/reposition, False otherwise
    """
    return byte8 in [0x09, 0x0A] and byte9 == 0x80


def update_parking_state(car_id: int, motion: str, service_direction: str) -> dict:
    """
    Update parking state machine and return current parking status.

    Tracks whether car is in a parking movement (repositioning without calls).
    Door suppression during parking is handled naturally by Type 0x20 — it
    does not report "opening" for parking stops.

    Args:
        car_id: Car number (1-4)
        motion: Motion state string from decode_motion_state()
        service_direction: Service direction from decode_service_direction()

    Returns:
        dict with:
        - 'is_parking': True while car is in parking mode
    """
    # Clear parking flag only when car has fully stopped at its destination.
    # Earlier this fired at the first leveling/aligning packet, but that left
    # a 1-2s gap where neither is_parking nor is_parked (the downstream
    # state-machine flag in elevator_sniffer.py) was True — UIs flickered
    # through the deceleration phases. Holding is_parking=True until motion
    # actually equals "stopped" lets is_parking and is_parked swap atomically
    # in the same packet.
    if state.parking_status[car_id] and motion == 'stopped':
        state.parking_status[car_id] = False

    # Cancel parking if the controller redirects to a real call mid-maneuver
    if state.parking_status[car_id] and service_direction != 'none':
        state.parking_status[car_id] = False

    # Update previous motion (kept for downstream consumers that want it)
    state.prev_motion[car_id] = motion

    return {
        'is_parking': state.parking_status[car_id],
    }


def set_parking_started(car_id: int):
    """Mark that a car has started parking (called when parking detected)."""
    state.parking_status[car_id] = True



def decode_service_direction(byte9: int) -> str:
    """
    Decode which direction the car is currently SERVING (responding to calls).

    Uses byte[9] bits 0-1:
    - bit 0 set = serving UP calls
    - bit 1 set = serving DOWN calls

    Args:
        byte9: Status flags byte (data[9])

    Returns:
        'up', 'down', 'both', or 'none'

    'none' means no active service direction (not responding to any call).
    Used by dispatch predictor for detecting when a car starts serving
    toward a pending hall call.
    """
    serving_up = bool(byte9 & 0x01)
    serving_down = bool(byte9 & 0x02)

    if serving_up and serving_down:
        return "both"
    elif serving_up:
        return "up"
    elif serving_down:
        return "down"
    else:
        return "none"


def decode_travel_direction(byte9: int) -> str:
    """
    Decode the car's TRAVEL direction from byte[9] upper nibble.

    Uses bits 4-7:
    - 0x80 = stopped (idle/parked)
    - 0xC0 = stopped (at floor, mapped from 'neutral')
    - 0xD0 = up (traveling up)
    - 0xE0 = down (traveling down)

    Args:
        byte9: Direction/service byte (data[9])

    Returns:
        'stopped', 'up', or 'down'
    """
    upper_nibble = byte9 & 0xF0

    if upper_nibble == 0xD0:
        return "up"
    elif upper_nibble == 0xE0:
        return "down"
    else:  # 0x80, 0xC0, or other
        return "stopped"


# ═══════════════════════════════════════════════════════════════════════════
# Hall Call Decoding
# ═══════════════════════════════════════════════════════════════════════════

def decode_hall_call_bitmask(payload: bytes) -> List[int]:
    """
    Decode hall call bitmask from Type 0x06 (UP) or Type 0x08 (DOWN) packets.

    byte[6] indicates floor mask length (same pattern as Type 0x02):
    - 0x02 = 2 bytes (floors 1-16)
    - 0x04 = 4 bytes (floors 1-32)
    - 0x06 = 6 bytes (floors 1-42)

    Uses physical floor encoding with word-swapped bitmask:
    - bytes[8:10]: bits 8-15 = physical 1-8, bits 0-7 = physical 9-16
    - bytes[10:12]: bits 8-15 = physical 17-24, bits 0-7 = physical 25-32
    - bytes[12:14]: bits 8-15 = physical 33-40, bit 0 = physical 41

    Args:
        payload: Raw packet bytes (CONTROLLER format)

    Returns:
        List of building floor numbers with active hall calls
    """
    if len(payload) < 10:
        return []

    # byte[6] indicates mask length (0x02, 0x04, or 0x06)
    mask_len = payload[6]
    if mask_len not in (0x02, 0x04, 0x06):
        # Unknown format, fall back to minimal decoding
        mask_len = 0x02

    floors = []

    # bytes[8:10] - floors 1-16 (physical) - always present
    v = int.from_bytes(payload[8:10], 'big')
    # bits 8-15: physical = bit - 7 (physical 1-8)
    for b in range(8, 16):
        if v & (1 << b):
            floors.append(physical_to_building(b - 7))
    # bits 0-7: physical = bit + 9 (physical 9-16)
    for b in range(0, 8):
        if v & (1 << b):
            floors.append(physical_to_building(b + 9))

    # bytes[10:12] - floors 17-32 (physical) - only if mask_len >= 4
    if mask_len >= 0x04 and len(payload) >= 12:
        v = int.from_bytes(payload[10:12], 'big')
        # bits 8-15: physical = bit + 9 (physical 17-24)
        for b in range(8, 16):
            if v & (1 << b):
                floors.append(physical_to_building(b + 9))
        # bits 0-7: physical = bit + 25 (physical 25-32)
        for b in range(0, 8):
            if v & (1 << b):
                floors.append(physical_to_building(b + 25))

    # bytes[12:14] - floors 33-42 (physical) - only if mask_len >= 6
    if mask_len >= 0x06 and len(payload) >= 14:
        v = int.from_bytes(payload[12:14], 'big')
        # bits 8-15: physical = bit + 25 (physical 33-40)
        for b in range(8, 16):
            if v & (1 << b):
                floor = physical_to_building(b + 25)
                if 1 <= floor <= 42:
                    floors.append(floor)
        # bit 0 in lower byte = physical 41 -> building 42
        if v & 1:
            floors.append(42)

    return sorted(set(floors))


def process_hall_call(payload: bytes, bank: int, direction: str) -> Tuple[List[dict], List[dict]]:
    """
    Process Type 0x06 (UP) or Type 0x08 (DOWN) hall call packets.

    Uses raw byte comparison for efficient change detection before decoding.
    Compares current bitmask against previous state and returns both
    added and cleared hall calls to keep state in sync.

    Args:
        payload: Raw packet bytes (CONTROLLER format)
        bank: Bank number (1 or 2)
        direction: "up" or "down"

    Returns:
        Tuple of (added, cleared):
        - added: List of new hall calls
        - cleared: List of cleared hall calls
        Returns ([], []) if no change detected.
    """
    key = (bank, direction)

    # Track when we last received a packet for this (bank, direction)
    import time
    state.hall_call_last_seen[key] = time.time()

    # Decode every packet and update bitmask unconditionally. Earlier we had a
    # raw-bytes dedupe gating this, but it could desync from hall_call_bitmask
    # and lock the system into a stale state with no recovery path. Decoding is
    # cheap (a few bit ops on 2-6 bytes); always doing it is safer.
    current_floors = set(decode_hall_call_bitmask(payload))
    prev_floors = state.hall_call_bitmask.get(key, set())

    added_floors = current_floors - prev_floors
    cleared_floors = prev_floors - current_floors

    state.hall_call_bitmask[key] = current_floors

    if not added_floors and not cleared_floors:
        return [], []

    source = '0x06' if direction == 'up' else '0x08'

    added = [
        {'bank': bank, 'floor': floor, 'direction': direction, 'action': 'add', 'source': source}
        for floor in sorted(added_floors)
    ]

    cleared = [
        {'bank': bank, 'floor': floor, 'direction': direction, 'action': 'clear', 'source': source}
        for floor in sorted(cleared_floors)
    ]

    return added, cleared


# ═══════════════════════════════════════════════════════════════════════════
# Floor Selection Decoding
# ═══════════════════════════════════════════════════════════════════════════

def get_floor_selection_change_key(payload: bytes) -> bytes:
    """
    Extract bytes for efficient floor selection change detection.

    Instead of decoding every packet, compare raw bytes first:
        if get_floor_selection_change_key(payload) == previous_key:
            return  # No change, skip decoding

    Returns bytes[8:14] (or shorter based on mask length).

    Args:
        payload: Raw Type 0x02 packet bytes

    Returns:
        Bytes slice for change comparison
    """
    if len(payload) >= 14:
        return payload[8:14]  # 6 bytes: covers F1-42
    elif len(payload) >= 12:
        return payload[8:12]  # 4 bytes: covers F1-32
    elif len(payload) >= 10:
        return payload[8:10]  # 2 bytes: covers F1-16
    else:
        return b''


def decode_type02_selections(payload: bytes) -> Set[int]:
    """
    Decode floor selections from Type 0x02 packet.

    Type 0x02 packets contain a floor selection BITMASK starting at byte[8].
    - byte[6] indicates mask length: 0x02=2 bytes, 0x04=4 bytes, 0x06=6 bytes
    - Each byte covers 8 floors using internal numbering
    - bit B in byte[8+i] = internal floor (i*8 + B + 1)
    - Building floor = internal + 1 if internal >= 13

    Args:
        payload: Raw packet bytes

    Returns:
        Set of building floor numbers that are selected
    """
    if len(payload) < 10:
        return set()

    # Verify Type 0x02 header
    if payload[1:5] != TYPE_02_HEADER:
        return set()

    # byte[6] indicates floor mask length
    mask_len = payload[6]
    if mask_len not in (0x02, 0x04, 0x06):
        return set()

    mask = payload[8:8 + mask_len]

    selected = set()
    for byte_idx, byte_val in enumerate(mask):
        for bit in range(8):
            if byte_val & (1 << bit):
                internal = byte_idx * 8 + bit + 1
                building = internal if internal < 13 else internal + 1
                if 1 <= building <= 42:
                    selected.add(building)

    return selected


def process_floor_selection(payload: bytes, car_id: int) -> Tuple[List[int], List[int], Set[int]]:
    """
    Process Type 0x02 floor selection packet.

    Uses raw byte comparison for efficient change detection before decoding.

    Args:
        payload: Raw packet bytes (Type 0x02)
        car_id: Car number (1-4)

    Returns:
        Tuple of (added, cleared, current_floors)
    """
    # Check raw bytes first for efficient change detection
    change_key = get_floor_selection_change_key(payload)
    if change_key == state.floor_selection_raw.get(car_id):
        return [], [], state.floor_selection_state.get(car_id, set())

    state.floor_selection_raw[car_id] = change_key

    current_floors = decode_type02_selections(payload)
    prev_floors = state.floor_selection_state.get(car_id, set())

    added_floors = current_floors - prev_floors
    cleared_floors = prev_floors - current_floors

    state.floor_selection_state[car_id] = current_floors

    return sorted(added_floors), sorted(cleared_floors), current_floors


# ═══════════════════════════════════════════════════════════════════════════
# Packet Type Detection
# ═══════════════════════════════════════════════════════════════════════════

def is_hall_call_packet(payload: bytes) -> bool:
    """Check if payload is a hall call packet (CONTROLLER format)."""
    return len(payload) >= 10 and payload[1:4] == CONTROLLER_HEADER


def is_floor_selection_packet(payload: bytes) -> bool:
    """Check if payload is a floor selection packet (Type 0x02)."""
    return len(payload) >= 10 and payload[1:5] == TYPE_02_HEADER


def is_motion_state_packet(payload: bytes) -> bool:
    """Check if payload is a motion state packet (Type 0x22)."""
    return (len(payload) >= 24 and
            payload[2] == 0x96 and
            payload[4] == 0x22)


def get_packet_type(payload: bytes) -> Optional[int]:
    """Get packet type byte if present."""
    if len(payload) >= 5:
        return payload[4]
    return None


def get_bank_from_controller(car_id_byte: int) -> Optional[int]:
    """Get bank number from controller car ID byte."""
    if car_id_byte == 0x11:
        return 1
    elif car_id_byte == 0x21:
        return 2
    return None


# ═══════════════════════════════════════════════════════════════════════════
# High-Level Packet Decoding
# ═══════════════════════════════════════════════════════════════════════════

def decode_motion_packet(payload: bytes) -> Optional[dict]:
    """
    Decode a Type 0x22 motion state packet into a complete status dict.

    Encapsulates all byte position knowledge - callers don't need to know
    that floor is at byte[12], motion at byte[8], etc.

    Args:
        payload: Raw packet bytes

    Returns:
        Dict with all decoded fields, or None if invalid packet:
        {
            'car_id': int,           # 1-4
            'floor': int,            # Building floor (1-42, skipping 13)
            'motion': str,           # Motion state
            'direction': str|None,   # 'up', 'down', or None
            'door': str,             # Door state (with smoothing applied)
            'raw_door': str,         # Door state (from Type 0x20, same as door)
            'travel_direction': str, # 'up', 'down', 'stopped'
            'service_direction': str,# 'up', 'down', 'both', 'none'
            'is_parking': bool,      # True if parking detected
        }
    """
    # Validate packet
    if not is_motion_state_packet(payload):
        return None

    # Extract car ID from byte[0]
    car_id = decode_car_id(payload[0])
    if car_id is None:
        return None

    # Extract raw bytes
    byte8 = payload[8]   # Motion state
    byte9 = payload[9]   # Direction/service flags
    byte12 = payload[12] # Internal floor number
    position_marker = (payload[14] << 8) | payload[15] if len(payload) > 15 else None

    # Decode all fields
    floor = decode_floor(byte12)
    motion, direction = decode_motion_state(byte8)
    travel_direction = decode_travel_direction(byte9)
    service_direction = decode_service_direction(byte9)
    is_parking = decode_parking_status(byte8, byte9)

    # Update parking state machine
    if is_parking:
        set_parking_started(car_id)
        print(f"[PARKING] Car {car_id} started parking at F{floor} (byte8=0x{byte8:02X}, byte9=0x{byte9:02X})")
    parking_info = update_parking_state(car_id, motion, service_direction)

    # Door state comes from Type 0x20 (authoritative source).
    # Type 0x22 motion states are NOT used for door inference — the "aligning"
    # motion (0x01/0x02) fires for all stops including parking/repositioning
    # where the door never actually opens.
    # For moving states, force "closed" (safety invariant).
    door = state.door_states[car_id]
    moving_states = ("moving", "slowing", "brake_release")
    if motion in moving_states:
        door = "closed"
        state.door_states[car_id] = "closed"
    suppressed_motion = motion

    return {
        'car_id': car_id,
        'floor': floor,
        'motion': suppressed_motion,
        'direction': direction,
        'door': door,
        'raw_door': door,
        'travel_direction': travel_direction,
        'service_direction': service_direction,
        'is_parking': parking_info['is_parking'],
        'position_marker': position_marker,
    }


def update_position_tracking(car_id: int, position_marker: int, floor: int, motion: str, now: float = None):
    """Track position marker changes for sub-floor speed estimation.

    Records marker transitions and maintains a short history for computing
    instantaneous speed from encoder tape position changes.
    """
    if now is None:
        now = time.time()

    prev_marker = state.position_marker.get(car_id)
    state.position_marker[car_id] = position_marker

    # Track marker transitions for speed measurement
    if prev_marker is not None and position_marker != prev_marker:
        history = state.marker_history[car_id]
        history.append((now, position_marker))
        # Keep only last 3 entries
        if len(history) > 3:
            state.marker_history[car_id] = history[-3:]
    elif motion in ("stopped", "aligning"):
        # Reset history when stopped (will rebuild on next trip)
        state.marker_history[car_id] = []


def get_marker_speed(car_id: int) -> Optional[float]:
    """Get instantaneous speed from position marker timing.

    Returns seconds between last two marker transitions, or None if unavailable.
    At cruise speed, markers change ~0.88s apart (~1 per floor).
    During acceleration near F1, markers are 0.4-0.6s apart (3-4 per floor).
    """
    history = state.marker_history.get(car_id)
    if not history or len(history) < 2:
        return None

    t1, _ = history[-2]
    t2, _ = history[-1]

    # Only valid if recent (within 3 seconds)
    if time.time() - t2 > 3.0:
        return None

    delta = t2 - t1
    if delta <= 0:
        return None

    return round(delta, 3)


def update_speed_tracking(car_id: int, floor: int, motion: str, now: float):
    """Track floor-to-floor speed from floor changes.

    Mirrors the predictor's former speed logic. Computes:
    - floor_speed: seconds per floor (current measurement)
    - peak_floor_speed: fastest s/floor this journey (before slowing)

    Also tracks motion_changed_at and accel_started_at for display_speed ramps.

    Uses speed_prev_motion (separate from prev_motion which parking state clobbers).
    """
    prev_motion = state.speed_prev_motion.get(car_id, "unknown")

    # Motion change timestamp
    if motion != prev_motion:
        state.motion_changed_at[car_id] = now

    # Acceleration start tracking
    accel_states = ("brake_release", "moving")
    if motion in accel_states and prev_motion not in accel_states:
        state.accel_started_at[car_id] = now
    elif motion in ("stopped", "aligning"):
        state.accel_started_at[car_id] = None

    # Floor-to-floor speed
    prev_floor = state.speed_prev_floor.get(car_id)
    prev_time = state.speed_prev_time.get(car_id)
    just_started = (motion == "moving" and prev_motion not in ("moving", "slowing"))

    if prev_floor is not None and floor != prev_floor and prev_time is not None:
        dt = now - prev_time
        # Use internal floors for distance (building skips floor 13, so F12→F14 = 1 physical floor)
        internal = floor if floor <= 12 else floor - 1
        prev_internal = prev_floor if prev_floor <= 12 else prev_floor - 1
        df = abs(internal - prev_internal)
        if df > 2:
            # Multi-floor jump (packet drops) — discard measurement, reset timing
            state.speed_prev_time[car_id] = now
        elif df > 0 and dt > 0:
            state.floor_speed[car_id] = dt / df
            # Track peak speed (fastest = lowest s/floor) while moving (not slowing)
            if motion == "moving":
                peak = state.peak_floor_speed.get(car_id)
                if peak is None or state.floor_speed[car_id] < peak:
                    state.peak_floor_speed[car_id] = state.floor_speed[car_id]
            state.speed_prev_time[car_id] = now
        else:
            state.speed_prev_time[car_id] = now
    elif just_started:
        # Set timing reference for first floor change of journey
        state.speed_prev_time[car_id] = now
    elif motion in ("stopped", "aligning"):
        # Car stopped - reset speed tracking for next journey
        state.floor_speed[car_id] = None
        state.peak_floor_speed[car_id] = None
        state.speed_prev_time[car_id] = None

    state.speed_prev_floor[car_id] = floor
    state.speed_prev_motion[car_id] = motion


def get_display_speed(car_id: int) -> float:
    """Synthetic speed (floors/sec) from motion phase + timing.

    Returns a smooth speed estimate suitable for UI display.
    Ramps up during acceleration, holds at cruise, ramps down during decel.
    """
    CRUISE_FPS = 1.14   # default cruise speed in floors/sec
    ACCEL_TIME = 3.0    # seconds to reach cruise
    DECEL_TIME = 4.0    # seconds to decelerate from cruise
    LEVEL_TIME = 1.5    # seconds for leveling phase

    now = time.time()
    motion = state.speed_prev_motion.get(car_id, "stopped")

    if motion in ("stopped", "door_locked", "pre_depart"):
        return 0.0

    # Determine cruise speed from measurements
    peak = state.peak_floor_speed.get(car_id)
    measured = state.floor_speed.get(car_id)
    cruise = (1.0 / peak) if (peak and 0 < peak < 2.0) else \
             (1.0 / measured) if (measured and 0 < measured < 2.0) else CRUISE_FPS

    if motion in ("brake_release", "moving"):
        started = state.accel_started_at.get(car_id)
        if started is None:
            return cruise
        t = now - started
        if t < ACCEL_TIME:
            return cruise * (t / ACCEL_TIME)
        if measured and 0 < measured < 2.0:
            return 1.0 / measured
        return cruise

    if motion == "slowing":
        changed = state.motion_changed_at.get(car_id)
        if changed is None:
            return cruise * 0.5
        t = now - changed
        progress = min(1.0, t / DECEL_TIME)
        return cruise - (cruise - 0.3) * progress

    if motion == "leveling":
        changed = state.motion_changed_at.get(car_id)
        if changed is None:
            return 0.15
        t = now - changed
        progress = min(1.0, t / LEVEL_TIME)
        return 0.3 * (1.0 - progress) + 0.05

    if motion == "aligning":
        return 0.02

    return 0.0
