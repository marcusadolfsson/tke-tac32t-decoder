#!/usr/bin/env python3
"""
Elevator Protocol MQTT Sniffer
================================
Sniffs elevator control packets from network traffic and publishes
decoded status information to an MQTT broker for real-time monitoring.

This module handles network capture and MQTT publishing.
Decoding logic is in the separate decoder.py module.

Usage: sudo python3 elevator_sniffer.py
"""

import sys
import os
from scapy.all import sniff, Raw
import paho.mqtt.client as mqtt
import json
import time
import threading

# Import decoder functions and state
from decoder import (
    # High-level packet decoding
    decode_motion_packet,
    decode_car_id,
    decode_type0x20_door,
    update_door_from_type0x20,
    decode_type0x1e_independent_service,
    decode_type0x1f_state,
    MAINTENANCE_TIMEOUT_SECONDS,
    process_hall_call,
    process_floor_selection,
    update_position_tracking,
    get_marker_speed,
    update_speed_tracking,
    get_display_speed,
    # Packet type detection
    is_hall_call_packet,
    is_floor_selection_packet,
    get_bank_from_controller,
    # Constants
    STALE_TIMEOUT_SECONDS,
    INDEPENDENT_SERVICE_TIMEOUT,
    CAR_STATUS_HEADER,
    CARS_IN_BANK,
    # State
    state,
)

# Pending hall call timeout (seconds)
# After TKE clears a hall call, hold it for up to this long waiting for door open
PENDING_HALL_CALL_TIMEOUT = 10

# Pending selection timeout (seconds)
# After TKE clears a selection, hold it for up to this long waiting for door open
PENDING_SELECTION_TIMEOUT = 10


# ═══════════════════════════════════════════════════════════════════════════
# Configuration Loading
# ═══════════════════════════════════════════════════════════════════════════

def load_config():
    """Load configuration from shared volume"""
    config_file = os.getenv('CONFIG_FILE', '/config/settings.json')
    default_config = {
        "mqtt": {
            "broker": "localhost",
            "port": 1883,
            "username": "",
            "password": ""
        },
        "network": {
            "interface": "eth0"
        }
    }

    try:
        if os.path.exists(config_file):
            with open(config_file, 'r') as f:
                config = json.load(f)
                print(f"Loaded configuration from {config_file}")
                return config
        else:
            print(f"Config file not found: {config_file}, using defaults")
            return default_config
    except Exception as e:
        print(f"Error loading config: {e}, using defaults")
        return default_config


# Load configuration
config = load_config()

# MQTT broker settings (from config file)
MQTT_BROKER = config.get("mqtt", {}).get("broker", "localhost")
MQTT_PORT = config.get("mqtt", {}).get("port", 1883)
MQTT_USERNAME = config.get("mqtt", {}).get("username", "")
MQTT_PASSWORD = config.get("mqtt", {}).get("password", "")
INTERFACE = config.get("network", {}).get("interface", "eth0")


# ═══════════════════════════════════════════════════════════════════════════
# Pending Hall Call Management
# ═══════════════════════════════════════════════════════════════════════════

def publish_hall_calls(bank: int, direction: str):
    """
    Publish hall calls for a bank/direction, combining active (from TKE) and pending floors.
    """
    # Get TKE-reported active floors
    active_floors = state.hall_call_bitmask.get((bank, direction), set())

    # Get pending floors (TKE cleared but waiting for door open)
    pending_floors = {
        key[1] for key, data in state.pending_hall_calls.items()
        if key[0] == bank and key[2] == direction
    }

    # Publish combined list with timestamp for staleness detection
    combined_floors = sorted(active_floors | pending_floors)
    message = {
        "floors": combined_floors,
        "timestamp": time.time()
    }
    mqtt_client.publish(
        f"elevator/bank{bank}/halls/{direction}",
        json.dumps(message),
        retain=True
    )


def publish_pending_hall_calls():
    """
    Publish pending hall call state for UI flash effect.
    Publishes to elevator/bank{N}/halls/pending
    """
    for bank in [1, 2]:
        pending_list = [
            {"floor": key[1], "direction": key[2]}
            for key, data in state.pending_hall_calls.items()
            if key[0] == bank
        ]
        mqtt_client.publish(
            f"elevator/bank{bank}/halls/pending",
            json.dumps(pending_list),
            retain=True
        )


def is_hall_call_being_served(bank: int, floor: int, direction: str):
    """
    Check if any car is currently serving this pending hall call (door open).
    Returns car_id if being served, None otherwise.

    A call is considered being served when a car is at the floor with door open/opening
    and service_direction matches the call direction.
    """
    for car_id in CARS_IN_BANK.get(bank, []):
        status = state.last_published_state.get(car_id)
        if not status:
            continue

        # Car must be at the floor
        if status.get("floor") != floor:
            continue

        # Door must be open or opening
        door = status.get("door")
        motion = status.get("motion")
        if door not in ("open", "opening"):
            continue

        # Service direction must match (or be "none" which can serve either)
        # SPECIAL CASE: Terminal floors have only one valid direction
        #   F1: Only UP is possible (no down from lobby)
        #   F42: Only DOWN is possible (no up from top)
        # So any door open at terminal floor serves that direction regardless of svc_dir
        svc_dir = status.get("service_direction", "none")
        is_terminal_match = (floor == 1 and direction == "up") or (floor == 42 and direction == "down")
        if svc_dir == "none" or svc_dir == direction or is_terminal_match:
            return car_id

    return None


def is_door_closed_for_car(car_id: int, floor: int):
    """
    Check if the specified car has door closed/closing at the given floor.
    Used to determine when a hall call has finished being served.
    """
    status = state.last_published_state.get(car_id)
    if not status:
        return False

    # Car must still be at the floor
    if status.get("floor") != floor:
        # Car left the floor - consider served
        return True

    # Door must be closing or closed
    door = status.get("door")
    motion = status.get("motion")
    if door in ("closing", "closed") or motion in ("door_locked", "moving", "slowing"):
        return True

    return False


def set_stop_reason(car_id: int, reason_type: str, direction: str, floor: int):
    """
    Set the stop reason for a car - why it stopped at the current floor.
    This persists until the car starts moving again.

    Args:
        car_id: The car ID
        reason_type: "hall_call" or "selection"
        direction: "up" or "down" (for hall calls) or None (for selections)
        floor: The floor where the stop reason applies
    """
    state.stop_reason[car_id] = {
        "type": reason_type,
        "direction": direction,
        "floor": floor,
    }
    print(f"Stop reason set: Car{car_id} at F{floor} for {reason_type} {direction or ''}")


def clear_stop_reason(car_id: int):
    """Clear the stop reason for a car (called when car starts moving)."""
    if car_id in state.stop_reason:
        reason = state.stop_reason.pop(car_id)
        print(f"Stop reason cleared: Car{car_id} (was {reason['type']} {reason.get('direction', '')} at F{reason['floor']})")


def clear_pending_hall_call(key: tuple, reason: str, car_id):
    """
    Clear a pending hall call and republish topics.
    """
    bank, floor, direction = key

    if key not in state.pending_hall_calls:
        return

    del state.pending_hall_calls[key]

    # Publish serve event (predictor uses this for outcome recording)
    serve_event = {
        "floor": floor,
        "direction": direction,
        "car": car_id,  # None if timeout/unknown
        "reason": reason
    }
    mqtt_client.publish(
        f"elevator/bank{bank}/halls/served",
        json.dumps(serve_event),
        retain=False
    )

    # Republish hall call list (now without this floor if not in TKE active)
    publish_hall_calls(bank, direction)

    # Republish pending state for UI
    publish_pending_hall_calls()

    car_info = f"Car{car_id}" if car_id else "unknown"
    print(f"Hall call SERVED: F{floor} {direction.upper()} by {car_info} ({reason})")


def check_pending_hall_calls():
    """
    Background thread that checks pending hall calls for door open or timeout.
    Runs every 2s (door-open is now handled immediately in car status handler).

    When a car serves a hall call (door opens at floor with matching svc_dir):
    1. Clear the pending hall call
    2. Set stop_reason for the car (persists until car moves)
    """
    while True:
        try:
            time.sleep(2.0)
            now = time.time()

            for key in list(state.pending_hall_calls.keys()):
                bank, floor, direction = key
                pending_data = state.pending_hall_calls[key]
                cleared_at = pending_data["cleared_at"]

                # Check if a car has door open at this floor
                serving_car = is_hall_call_being_served(bank, floor, direction)
                if serving_car:
                    # Set stop_reason for this car (why it stopped here)
                    set_stop_reason(serving_car, "hall_call", direction, floor)
                    clear_pending_hall_call(key, "door_open", serving_car)
                    continue

                # Check timeout (no car arrived)
                if now - cleared_at > PENDING_HALL_CALL_TIMEOUT:
                    clear_pending_hall_call(key, "timeout", None)

            # Check for stale hall call bitmasks: if TKE has stopped sending
            # any Type 0x06/0x08 packets for this (bank, direction) for 5 min,
            # the bitmask is stale. Note: with the dedupe removed every packet
            # now updates the bitmask, so this is mostly a fallback for TKE
            # going completely silent on a direction.
            for key in list(state.hall_call_bitmask.keys()):
                if not state.hall_call_bitmask[key]:
                    continue  # Already empty, nothing to clear
                last_seen = state.hall_call_last_seen.get(key, 0)
                if last_seen > 0 and now - last_seen > 300.0:
                    bank, direction = key
                    old_floors = state.hall_call_bitmask[key]
                    state.hall_call_bitmask[key] = set()
                    print(f"[STALE] Cleared stale {direction.upper()} calls for Bank{bank}: {old_floors} (no packet in {now - last_seen:.0f}s)")
                    publish_hall_calls(bank, direction)

        except Exception as e:
            print(f"Error in pending hall call check thread: {e}", file=sys.stderr)


# ═══════════════════════════════════════════════════════════════════════════
# Pending Selection Management
# ═══════════════════════════════════════════════════════════════════════════

def publish_selections(car_id: int):
    """
    Publish selections for a car, combining active (from TKE) and pending floors.
    """
    # Get TKE-reported active floors
    active_floors = state.floor_selection_state.get(car_id, set())

    # Get pending floors (TKE cleared but waiting for door open)
    pending_floors = {
        key[1] for key, data in state.pending_selections.items()
        if key[0] == car_id
    }

    # Publish combined list
    combined_floors = sorted(active_floors | pending_floors)
    mqtt_client.publish(
        f"elevator/car{car_id}/selections",
        json.dumps(combined_floors),
        retain=True
    )



def is_selection_being_served(car_id: int, floor: int):
    """
    Check if a pending selection is being served (car at floor with door open).
    Returns True if being served, False otherwise.
    """
    status = state.last_published_state.get(car_id)
    if not status:
        return False

    # Car must be at the floor
    if status.get("floor") != floor:
        return False

    # Door must be open or opening
    door = status.get("door")
    motion = status.get("motion")
    if door in ("open", "opening"):
        return True

    return False


def clear_pending_selection(key: tuple, reason: str):
    """
    Clear a pending selection and republish topics.
    """
    car_id, floor = key

    if key not in state.pending_selections:
        return

    del state.pending_selections[key]

    # Publish serve event
    serve_event = {
        "floor": floor,
        "car": car_id,
        "reason": reason
    }
    mqtt_client.publish(
        f"elevator/car{car_id}/selections/served",
        json.dumps(serve_event),
        retain=False
    )

    # Republish selections (now without this floor if not in TKE active)
    publish_selections(car_id)

    print(f"Selection SERVED: Car{car_id} F{floor} ({reason})")


def check_pending_selections():
    """
    Background thread that checks pending selections for door open or timeout.
    Runs every 2s (door-open is now handled immediately in car status handler).

    When a car serves a selection (door opens at floor):
    1. Clear the pending selection
    2. Set stop_reason for the car (persists until car moves)
    """
    while True:
        try:
            time.sleep(2.0)
            now = time.time()

            for key in list(state.pending_selections.keys()):
                car_id, floor = key
                pending_data = state.pending_selections[key]
                cleared_at = pending_data["cleared_at"]

                # Check if car has door open at this floor
                if is_selection_being_served(car_id, floor):
                    # Set stop_reason for this car (why it stopped here)
                    set_stop_reason(car_id, "selection", None, floor)
                    clear_pending_selection(key, "door_open")
                    continue

                # Check timeout (car never arrived)
                if now - cleared_at > PENDING_SELECTION_TIMEOUT:
                    clear_pending_selection(key, "timeout")

        except Exception as e:
            print(f"Error in pending selection check thread: {e}", file=sys.stderr)


# ═══════════════════════════════════════════════════════════════════════════
# Packet Processing
# ═══════════════════════════════════════════════════════════════════════════

def embedded_status_records(payload):
    """
    Return the status records that are not first in a car's datagram.

    A car can pack several records (type, sub, length, counter, data) behind
    one 4-byte header. The decoders look at the first record only, which is
    enough while a car is running. A car that has restarted in safe mode was
    seen sending every 0x1f and 0x22 behind a 0x1e, so its mode was never read
    and the stale check then called it secure.

    Each record comes back with the header in front, so the decoders can take
    it as if it had arrived alone. Mode records (0x1e, 0x1f) always count;
    motion (0x22) only until the car has a first published status, because
    mode changes are published by updating that status.
    """
    if payload[1:4] != CAR_STATUS_HEADER:
        return []
    car_id = decode_car_id(payload[0])
    if car_id is None:
        return []
    records = []
    i = 4
    while i + 4 <= len(payload):
        end = i + 4 + payload[i + 2]
        if end > len(payload):
            break
        if i > 4 and (payload[i] in (0x1e, 0x1f)
                      or (payload[i] == 0x22
                          and car_id not in state.last_published_state)):
            records.append(payload[:4] + payload[i:end])
        i = end
    return records


def process_packet(packet):
    """Process a captured packet, then any status records packed behind its first."""
    if not packet.haslayer(Raw):
        return
    payload = bytes(packet[Raw].load)
    process_payload(payload)
    try:
        records = embedded_status_records(payload)
    except Exception as e:
        print(f"Error splitting packet: {e}")
        return
    for record in records:
        process_payload(record)


def process_payload(payload):
    """
    Process one datagram payload, decoding its first record.

    Examines packets to identify elevator messages, decodes them using
    the decoder module, and publishes the status to MQTT.

    Args:
        payload: Raw UDP payload bytes
    """
    try:
        # Check minimum length for processing
        if len(payload) < 5:
            return

        # ═══════════════════════════════════════════════════════════════
        # Liveness tracking — any packet from a known car counts
        # ═══════════════════════════════════════════════════════════════
        # Track the most recent packet timestamp across ALL data streams
        # (0x22 motion, 0x20 door, 0x1e status-ack, 0x7c floor lock, 0x38
        # building config, 0x3e device identity, 0xff ACKs, etc.). A car
        # that's parked and idle may go quiet on 0x22 specifically while
        # still emitting other types — those still mean the controller is
        # alive on the network. This drives the offline watchdog.
        if (len(payload) >= 5
                and payload[1:4] in (CAR_STATUS_HEADER, b'\x02\x32\xc8')):
            liveness_car_id = decode_car_id(payload[0])
            if liveness_car_id is not None:
                state.last_packet_time[liveness_car_id] = time.time()

        # ═══════════════════════════════════════════════════════════════
        # Independent Service Detection (Type 0x7c floor lock packets)
        # ═══════════════════════════════════════════════════════════════
        # Track Type 0x7c timestamps — absence indicates independent service
        if payload[1:4] == CAR_STATUS_HEADER and payload[4] == 0x7c:
            car_id = decode_car_id(payload[0])
            if car_id is not None:
                state.last_type7c_time[car_id] = time.time()

        # ═══════════════════════════════════════════════════════════════
        # Hall Call Detection (Type 0x06 UP and 0x08 DOWN)
        # ═══════════════════════════════════════════════════════════════
        if is_hall_call_packet(payload):
            car_id_byte = payload[0]
            packet_type = payload[4]

            # Only process from group controllers (0x11=Bank1, 0x21=Bank2)
            bank = get_bank_from_controller(car_id_byte)
            if bank is not None:
                # Type 0x06: Hall Calls UP
                if packet_type == 0x06:
                    added, cleared = process_hall_call(payload, bank, "up")
                    pending_changed = False

                    for call in added:
                        floor = call['floor']
                        print(f"Hall call UP: Floor {floor} (Bank {call['bank']})")
                        # If this floor was pending, remove from pending (TKE re-added it)
                        pending_key = (bank, floor, "up")
                        if pending_key in state.pending_hall_calls:
                            del state.pending_hall_calls[pending_key]
                            pending_changed = True
                        # If a car is already at this floor with door open, set stop_reason
                        # immediately (don't wait for call to clear + background thread)
                        serving_car = is_hall_call_being_served(bank, floor, "up")
                        if serving_car:
                            set_stop_reason(serving_car, "hall_call", "up", floor)

                    for call in cleared:
                        floor = call['floor']
                        # Move to pending instead of removing - wait for door open
                        pending_key = (bank, floor, "up")
                        state.pending_hall_calls[pending_key] = {"cleared_at": time.time()}
                        pending_changed = True
                        print(f"Hall call PENDING UP: Floor {floor} (Bank {call['bank']}) - waiting for door open")

                        # Immediately check if a car is already serving this call
                        # (handles race condition where door opened before TKE cleared the call)
                        serving_car = is_hall_call_being_served(bank, floor, "up")
                        if serving_car:
                            set_stop_reason(serving_car, "hall_call", "up", floor)
                            clear_pending_hall_call(pending_key, "door_open_immediate", serving_car)

                    if added or cleared or pending_changed:
                        publish_hall_calls(bank, "up")
                        if pending_changed:
                            publish_pending_hall_calls()
                        return

                # Type 0x08: Hall Calls DOWN
                elif packet_type == 0x08:
                    added, cleared = process_hall_call(payload, bank, "down")
                    pending_changed = False

                    for call in added:
                        floor = call['floor']
                        print(f"Hall call DOWN: Floor {floor} (Bank {call['bank']})")
                        # If this floor was pending, remove from pending (TKE re-added it)
                        pending_key = (bank, floor, "down")
                        if pending_key in state.pending_hall_calls:
                            del state.pending_hall_calls[pending_key]
                            pending_changed = True
                        # If a car is already at this floor with door open, set stop_reason
                        # immediately (don't wait for call to clear + background thread)
                        serving_car = is_hall_call_being_served(bank, floor, "down")
                        if serving_car:
                            set_stop_reason(serving_car, "hall_call", "down", floor)

                    for call in cleared:
                        floor = call['floor']
                        # Move to pending instead of removing - wait for door open
                        pending_key = (bank, floor, "down")
                        state.pending_hall_calls[pending_key] = {"cleared_at": time.time()}
                        pending_changed = True
                        print(f"Hall call PENDING DOWN: Floor {floor} (Bank {call['bank']}) - waiting for door open")

                        # Immediately check if a car is already serving this call
                        # (handles race condition where door opened before TKE cleared the call)
                        serving_car = is_hall_call_being_served(bank, floor, "down")
                        if serving_car:
                            set_stop_reason(serving_car, "hall_call", "down", floor)
                            clear_pending_hall_call(pending_key, "door_open_immediate", serving_car)

                    if added or cleared or pending_changed:
                        publish_hall_calls(bank, "down")
                        if pending_changed:
                            publish_pending_hall_calls()
                        return

        # ═══════════════════════════════════════════════════════════════
        # Floor Selection Detection (Type 0x02 packets)
        # ═══════════════════════════════════════════════════════════════
        car_id = decode_car_id(payload[0])
        if car_id is not None and is_floor_selection_packet(payload):
            added, cleared, current_floors = process_floor_selection(payload, car_id)

            pending_changed = False

            # For added selections, remove from pending if they were there
            for floor in added:
                print(f"Selection: Car{car_id} F{floor}")
                pending_key = (car_id, floor)
                if pending_key in state.pending_selections:
                    del state.pending_selections[pending_key]
                    pending_changed = True

            # For cleared selections, move to pending instead of removing
            for floor in cleared:
                pending_key = (car_id, floor)
                state.pending_selections[pending_key] = {"cleared_at": time.time()}
                pending_changed = True
                print(f"Selection PENDING: Car{car_id} F{floor} - waiting for door open")

            if added or cleared or pending_changed:
                publish_selections(car_id)
            # Don't return - Type 0x02 may contain embedded Type 0x22 data

        # ═══════════════════════════════════════════════════════════════
        # Type 0x20 Door State Processing (Authoritative door source)
        # ═══════════════════════════════════════════════════════════════
        if (len(payload) >= 12 and payload[1:4] == CAR_STATUS_HEADER
                and payload[4] == 0x20):
            result = decode_type0x20_door(payload)
            if result and result['door']:
                t20_car_id = result['car_id']
                new_door = update_door_from_type0x20(t20_car_id, result['door'])
                # Check if door changed from last published state
                last = state.last_published_state.get(t20_car_id)
                if last and last.get('door') != new_door:
                    # Re-publish status with updated door
                    last['door'] = new_door
                    topic = f"elevator/car{t20_car_id}/status"
                    mqtt_client.publish(topic, json.dumps(last), retain=True)
                    print(f"Car {t20_car_id}: Door update from Type 0x20: {new_door} (byte8=0x{result['raw_byte8']:02x})")

                    # Immediately check if this door-open serves any pending hall calls or selections
                    if new_door in ("open", "opening"):
                        floor = last.get("floor")
                        service_direction = last.get("service_direction", "none")
                        if floor is not None:
                            bank = 1 if t20_car_id in [1, 2, 3] else 2
                            for key in list(state.pending_hall_calls.keys()):
                                key_bank, key_floor, key_direction = key
                                if key_bank == bank and key_floor == floor:
                                    svc_dir = service_direction
                                    if svc_dir == "none" or svc_dir == key_direction:
                                        set_stop_reason(t20_car_id, "hall_call", key_direction, floor)
                                        clear_pending_hall_call(key, "door_open", t20_car_id)
                            for key in list(state.pending_selections.keys()):
                                sel_car_id, sel_floor = key
                                if sel_car_id == t20_car_id and sel_floor == floor:
                                    set_stop_reason(t20_car_id, "selection", None, floor)
                                    clear_pending_selection(key, "door_open")

        # ═══════════════════════════════════════════════════════════════
        # Type 0x1e Independent Service flag
        # ═══════════════════════════════════════════════════════════════
        if (len(payload) >= 9 and payload[1:4] == CAR_STATUS_HEADER
                and payload[4] == 0x1e):
            is_result = decode_type0x1e_independent_service(payload)
            if is_result:
                is_car_id = is_result['car_id']
                new_is = is_result['independent_service']
                if state.independent_service[is_car_id] != new_is:
                    state.independent_service[is_car_id] = new_is
                    # is_maintenance derives to NOT(secure or safe or IS),
                    # so flipping IS may flip maintenance too.
                    new_maintenance = (not state.is_secure[is_car_id]
                                       and not state.safe_mode[is_car_id]
                                       and not new_is)
                    state.is_maintenance[is_car_id] = new_maintenance
                    last = state.last_published_state.get(is_car_id)
                    if last:
                        last['is_independent_service'] = new_is
                        last['is_maintenance'] = new_maintenance
                        topic = f"elevator/car{is_car_id}/status"
                        mqtt_client.publish(topic, json.dumps(last), retain=True)
                    label = "INDEPENDENT SERVICE" if new_is else "NORMAL SERVICE"
                    print(f"Car {is_car_id}: {label} (Type 0x1e byte[8]=0x{is_result['raw_byte8']:02x})")

        # ═══════════════════════════════════════════════════════════════
        # Type 0x1f primary-state decoder (Secure / Safe / Watchdog overlay)
        # ═══════════════════════════════════════════════════════════════
        # Three independent bits in byte[8]:
        #   bit 5 (0x20) → Secure operational (set in Secure, cleared in Safe/IS)
        #   bit 4 (0x10) → Independent Service (Type 0x1f-side cross-check)
        #   bit 3 (0x08) → Watchdog / FD WDOG (overlay; car still operational)
        # is_maintenance is DERIVED: NOT is_secure AND NOT is_safe_mode (and not
        # offline). Watchdog and Independent are overlays (can co-occur with
        # any primary state).
        if (len(payload) >= 9 and payload[1:4] == CAR_STATUS_HEADER
                and payload[4] == 0x1f):
            t1f_result = decode_type0x1f_state(payload)
            if t1f_result:
                t1f_car_id = t1f_result['car_id']
                state.last_type1f_time[t1f_car_id] = time.time()
                new_safe = t1f_result['safe_mode']
                new_secure = t1f_result['secure']
                new_watchdog = t1f_result['watchdog']
                new_recall = t1f_result['fire_recall']
                new_firefighter = t1f_result['firefighter']
                # Maintenance is derived: not Secure AND not Safe AND not
                # Independent Service (and not Offline — handled separately).
                # IS is treated as a primary state, not an overlay on
                # Maintenance, so it excludes is_maintenance.
                new_maintenance = ((not new_secure) and (not new_safe)
                                   and (not state.independent_service[t1f_car_id]))
                changed = (state.safe_mode[t1f_car_id] != new_safe
                           or state.is_secure[t1f_car_id] != new_secure
                           or state.is_watchdog[t1f_car_id] != new_watchdog
                           or state.is_maintenance[t1f_car_id] != new_maintenance
                           or state.is_fire_recall[t1f_car_id] != new_recall
                           or state.is_firefighter[t1f_car_id] != new_firefighter)
                state.safe_mode[t1f_car_id] = new_safe
                state.is_secure[t1f_car_id] = new_secure
                state.is_watchdog[t1f_car_id] = new_watchdog
                state.is_maintenance[t1f_car_id] = new_maintenance
                state.is_fire_recall[t1f_car_id] = new_recall
                state.is_firefighter[t1f_car_id] = new_firefighter
                if changed:
                    last = state.last_published_state.get(t1f_car_id)
                    if last:
                        last['is_safe_mode'] = new_safe
                        last['is_secure'] = new_secure
                        last['is_watchdog'] = new_watchdog
                        last['is_maintenance'] = new_maintenance
                        last['is_fire_recall'] = new_recall
                        last['is_firefighter'] = new_firefighter
                        topic = f"elevator/car{t1f_car_id}/status"
                        mqtt_client.publish(topic, json.dumps(last), retain=True)
                    if new_secure:
                        label = "SECURE" + (" + WATCHDOG" if new_watchdog else "")
                    elif new_safe:
                        label = "SAFE"
                    elif new_recall:
                        label = "FIRE RECALL"
                    elif new_firefighter:
                        label = "FIREFIGHTER CONTROL"
                    else:
                        label = "MAINTENANCE"
                    print(f"Car {t1f_car_id}: {label} "
                          f"(Type 0x1f byte[8]=0x{t1f_result['raw_byte8']:02x})")

        # ═══════════════════════════════════════════════════════════════
        # Motion State Packet Processing (Type 0x22)
        # ═══════════════════════════════════════════════════════════════
        # Decode entire packet - decoder knows all byte positions
        decoded = decode_motion_packet(payload)
        if decoded is None:
            return

        car_id = decoded['car_id']
        floor = decoded['floor']
        motion_state = decoded['motion']
        direction = decoded['direction']
        door = decoded['door']
        travel_direction = decoded['travel_direction']
        service_direction = decoded['service_direction']
        is_parking = decoded['is_parking']

        # ── is_parked state machine ──
        # Latches True after a parking maneuver completes at a stop with
        # closed doors; clears the moment the car departs or the door opens.
        # Floor doesn't matter — the parking floor can change.
        if is_parking:
            state.was_parking[car_id] = True
        if door in ("opening", "open") or service_direction in ("up", "down"):
            # call assigned mid-park, or door action of any kind ends the park
            state.was_parking[car_id] = False
        if (state.was_parking[car_id]
                and motion_state == "stopped"
                and door == "closed"):
            state.is_parked[car_id] = True
        elif state.is_parked[car_id] and (motion_state != "stopped" or door != "closed"):
            # departed or door no longer closed → no longer parked
            state.is_parked[car_id] = False
            state.was_parking[car_id] = False
        is_parked = state.is_parked[car_id]

        # last_packet_time is updated above for any car packet (liveness
        # across all data streams). current_time still needed locally below.
        current_time = time.time()

        # Track position marker for sub-floor speed estimation
        if decoded.get('position_marker') is not None:
            update_position_tracking(
                car_id, decoded['position_marker'],
                floor, motion_state, current_time
            )

        # Track floor-to-floor speed
        update_speed_tracking(car_id, floor, motion_state, current_time)

        # ── Feed quality tracking ──
        # Detect floor skips and time gaps per car
        prev_floor = state.feed_last_floor.get(car_id)
        prev_time = state.feed_last_motion_time.get(car_id)

        if prev_floor is not None and prev_time is not None:
            floor_diff = abs(floor - prev_floor)
            time_gap = current_time - prev_time

            # Floor skip: car moved more than 2 floors between updates while in motion
            if floor_diff > 2 and motion_state in ("moving", "slowing", "leveling"):
                state.feed_floor_skips[car_id].append((current_time, floor_diff))
                print(f"[FEED] Car{car_id}: skipped {floor_diff} floors (F{prev_floor}→F{floor}, gap={time_gap:.1f}s)", flush=True)

        state.feed_last_floor[car_id] = floor
        state.feed_last_motion_time[car_id] = current_time

        # Prune old entries outside the rolling window
        cutoff = current_time - state.feed_quality_window
        for car in list(state.feed_floor_skips.keys()):
            state.feed_floor_skips[car] = [(t, v) for t, v in state.feed_floor_skips[car] if t > cutoff]

        # Clear stop_reason when car starts moving
        prev_motion = state.last_published_state.get(car_id, {}).get("motion", "unknown")
        if motion_state in ("moving", "brake_release") and prev_motion not in ("moving", "brake_release"):
            clear_stop_reason(car_id)

        # Get current stop_reason for this car
        stop_reason = state.stop_reason.get(car_id)

        # Set stop_reason early when car is slowing/leveling at a floor
        # with a pending hall call or selection (don't wait for door open)
        if motion_state in ("slowing", "leveling") and not stop_reason:
            bank = 1 if car_id in [1, 2, 3] else 2
            # Check pending hall calls at this floor
            # Require svc_dir to match (not "none") to avoid false matches
            # when car is just slowing through a floor with a hall call
            for key in state.pending_hall_calls.keys():
                key_bank, key_floor, key_direction = key
                if key_bank == bank and key_floor == floor:
                    svc_dir = service_direction
                    if svc_dir == key_direction:
                        set_stop_reason(car_id, "hall_call", key_direction, floor)
                        stop_reason = state.stop_reason.get(car_id)
                        break
            # Check active/pending selections at this floor
            if not stop_reason:
                active_floors = state.floor_selection_state.get(car_id, set())
                pending_sel_floors = {
                    key[1] for key, data in state.pending_selections.items()
                    if key[0] == car_id
                }
                if floor in active_floors or floor in pending_sel_floors:
                    set_stop_reason(car_id, "selection", None, floor)
                    stop_reason = state.stop_reason.get(car_id)

        # Check if state has changed since last publish
        last_state = state.last_published_state.get(car_id)
        if last_state is None:
            state_changed = True
        else:
            state_changed = (
                last_state["floor"] != floor or
                last_state["motion"] != motion_state or
                last_state["direction"] != direction or
                last_state["door"] != door or
                last_state.get("travel_direction") != travel_direction or
                last_state.get("service_direction") != service_direction or
                last_state.get("is_parking") != is_parking or
                last_state.get("is_parked") != is_parked or
                last_state.get("is_independent_service") != state.independent_service[car_id] or
                last_state.get("is_safe_mode") != state.safe_mode[car_id] or
                last_state.get("is_secure") != state.is_secure[car_id] or
                last_state.get("is_maintenance") != state.is_maintenance[car_id] or
                last_state.get("is_watchdog") != state.is_watchdog[car_id] or
                last_state.get("is_fire_recall") != state.is_fire_recall[car_id] or
                last_state.get("is_firefighter") != state.is_firefighter[car_id] or
                last_state.get("stop_reason") != stop_reason
            )

        if state_changed:
            # display_direction: follows physical direction while moving,
            # holds last direction when stopped.
            # service_direction overrides held value when it changes (including "none" → null).
            svc = service_direction if service_direction in ("up", "down") else None
            # Don't let service_direction force impossible directions at terminal floors
            if floor == 1 and svc == "down":
                svc = None
            elif floor == 42 and svc == "up":
                svc = None
            if direction:
                # Moving — use physical direction
                display_direction = direction
            elif motion_state in ("stopped", "aligning", "door_locked", "leveling"):
                # Stopped — apply rules
                if svc != state.last_display_direction.get(car_id):
                    # Service direction changed (including clearing to None) — apply it
                    display_direction = svc
                else:
                    # Hold the last direction (fall back to svc/travel on cold start)
                    display_direction = (state.last_display_direction.get(car_id)
                                         or svc or travel_direction)
            else:
                # Transitional states — hold last direction
                display_direction = (state.last_display_direction.get(car_id)
                                     or svc or travel_direction)

            state.last_display_direction[car_id] = display_direction

            status = {
                "floor": floor,
                "motion": motion_state,
                "direction": direction,
                "door": door,
                "travel_direction": travel_direction,
                "service_direction": service_direction,
                "display_direction": display_direction,
                "is_parking": is_parking,
                "is_parked": is_parked,
                "is_offline": motion_state == "offline",
                "is_independent_service": state.independent_service[car_id],
                "is_safe_mode": state.safe_mode[car_id],
                "is_secure": state.is_secure[car_id],
                "is_maintenance": state.is_maintenance[car_id],
                "is_watchdog": state.is_watchdog[car_id],
                "is_fire_recall": state.is_fire_recall[car_id],
                "is_firefighter": state.is_firefighter[car_id],
                "stop_reason": stop_reason,
                "marker_speed": get_marker_speed(car_id),
                "current_speed": state.floor_speed.get(car_id),
                "peak_speed": state.peak_floor_speed.get(car_id),
                "display_speed": round(get_display_speed(car_id), 2),
            }

            topic = f"elevator/car{car_id}/status"
            mqtt_client.publish(topic, json.dumps(status), retain=True)

            state.last_published_state[car_id] = status.copy()

            print(f"Car {car_id}: Floor {floor:2d} | Motion: {motion_state:15s} | Dir: {str(direction):4s} | Door: {door:7s} | Travel: {travel_direction:7s} | Service: {service_direction}")

            # Immediately check if this door-open serves any pending/active hall calls or selections
            # This makes clears simultaneous with car status, eliminating polling lag
            if door in ("open", "opening"):
                bank = 1 if car_id in [1, 2, 3] else 2
                # Check pending hall calls
                for key in list(state.pending_hall_calls.keys()):
                    key_bank, key_floor, key_direction = key
                    if key_bank == bank and key_floor == floor:
                        svc_dir = service_direction
                        if svc_dir == "none" or svc_dir == key_direction:
                            set_stop_reason(car_id, "hall_call", key_direction, floor)
                            clear_pending_hall_call(key, "door_open", car_id)
                # Check active hall calls (not yet cleared by TKE)
                # When a hall call arrives at a floor where the car is already stopped,
                # TKE may not clear it from the bitmask until after door opens.
                # Set stop_reason immediately so the predictor knows a passenger is boarding.
                current_stop_reason = state.stop_reason.get(car_id, {})
                if current_stop_reason.get("type") != "hall_call":
                    for hc_dir in ("up", "down"):
                        active_floors = state.hall_call_bitmask.get((bank, hc_dir), set())
                        if floor in active_floors:
                            svc_dir = service_direction
                            if svc_dir == "none" or svc_dir == hc_dir:
                                set_stop_reason(car_id, "hall_call", hc_dir, floor)
                                break
                # Check pending selections
                for key in list(state.pending_selections.keys()):
                    sel_car_id, sel_floor = key
                    if sel_car_id == car_id and sel_floor == floor:
                        set_stop_reason(car_id, "selection", None, floor)
                        clear_pending_selection(key, "door_open")

    except Exception as e:
        print(f"Error processing packet: {e}", file=sys.stderr)


# ═══════════════════════════════════════════════════════════════════════════
# Feed Quality Monitoring
# ═══════════════════════════════════════════════════════════════════════════

def publish_feed_quality():
    """
    Background thread that publishes feed quality metrics every 30 seconds.
    Tracks floor skips per car over a 5-minute rolling window.
    """
    while True:
        try:
            time.sleep(30)
            now = time.time()
            cutoff = now - state.feed_quality_window

            per_car = {}
            degraded_count = 0

            for car_id in [1, 2, 3, 4]:
                skips = [(t, v) for t, v in state.feed_floor_skips.get(car_id, []) if t > cutoff]

                total_floors_skipped = sum(v for _, v in skips)
                max_skip = max((v for _, v in skips), default=0)

                car_degraded = max_skip > 5 or len(skips) > 5
                if car_degraded:
                    degraded_count += 1

                per_car[f"car{car_id}"] = {
                    "skip_events": len(skips),
                    "total_floors_skipped": total_floors_skipped,
                    "max_skip": max_skip,
                    "degraded": car_degraded
                }

            # Top-level degraded only when 3+ cars affected (system-wide issue)
            degraded = degraded_count >= 3

            payload = {
                "timestamp": now,
                "window_seconds": state.feed_quality_window,
                "degraded": degraded,
                "cars": per_car
            }

            mqtt_client.publish("elevator/feed_quality", json.dumps(payload), retain=True)

            if degraded:
                summary_parts = []
                for car_key, metrics in per_car.items():
                    if metrics["degraded"]:
                        summary_parts.append(
                            f"{car_key}: {metrics['skip_events']} skips (max {metrics['max_skip']}fl)"
                        )
                print(f"[FEED DEGRADED] {'; '.join(summary_parts)}", flush=True)

        except Exception as e:
            print(f"Error in feed quality thread: {e}", file=sys.stderr)


# ═══════════════════════════════════════════════════════════════════════════
# Stale Data Detection
# ═══════════════════════════════════════════════════════════════════════════

def check_stale_elevators():
    """
    Background thread that checks for stale elevator data and independent service.

    Checks (in order):
    1. OFFLINE: No packets of any type from this car for
       STALE_TIMEOUT_SECONDS → mark offline. Liveness is tracked across
       all data streams in process_packet (0x22, 0x20, 0x1e, 0x7c, 0x38,
       0x3e, etc.) since a parked/idle car may go silent on 0x22 but keep
       sending other types.
    2. INDEPENDENT SERVICE: No Type 0x7c packets for INDEPENDENT_SERVICE_TIMEOUT
       while car is still online → mark independent service
    """
    while True:
        try:
            time.sleep(10)
            current_time = time.time()

            for car_id, last_time in list(state.last_packet_time.items()):
                time_since_last = current_time - last_time

                # 1) OFFLINE CHECK (takes priority)
                if time_since_last > STALE_TIMEOUT_SECONDS:
                    last_state = state.last_published_state.get(car_id, {})

                    if last_state.get("motion") != "offline":
                        stale_status = {
                            "floor": None,
                            "motion": "offline",
                            "direction": None,
                            "door": "unknown",
                            "travel_direction": None,
                            "service_direction": None,
                            "display_direction": None,
                            "is_parking": False,
                            "is_parked": False,
                            "is_offline": True,
                            "is_independent_service": False,
                            "is_safe_mode": False,
                            "is_secure": False,
                            "is_maintenance": False,
                            "is_watchdog": False,
                            "is_fire_recall": False,
                            "is_firefighter": False
                        }

                        topic = f"elevator/car{car_id}/status"
                        mqtt_client.publish(topic, json.dumps(stale_status), retain=True)

                        state.last_published_state[car_id] = stale_status

                        print(f"Car {car_id}: OFFLINE (no data for {int(time_since_last)}s)")

                    # Clear independent flag — can't be independent if offline
                    state.independent_service[car_id] = False
                    # Clear all primary-state flags — unknown while offline
                    state.safe_mode[car_id] = False
                    state.is_secure[car_id] = False
                    state.is_maintenance[car_id] = False
                    state.is_watchdog[car_id] = False
                    state.is_fire_recall[car_id] = False
                    state.is_firefighter[car_id] = False
                    # Clear parked state too — can't know if still parked
                    state.is_parked[car_id] = False
                    state.was_parking[car_id] = False
                    continue  # Skip further checks for offline cars

                # Independent Service is now detected from Type 0x1e byte[8] bit 3
                # in the live packet dispatcher above; nothing periodic needed here.

                # Type 0x1f staleness: if silent for >MAINTENANCE_TIMEOUT_SECONDS
                # AND other packets still arriving, the car is in a state that
                # suppresses Type 0x1f (e.g. HW VID F). Clear is_secure/
                # is_safe_mode/is_watchdog — is_maintenance falls out as the
                # derived value (NOT is_secure AND NOT is_safe_mode).
                # If general silence is also setting in (about to go offline),
                # leave is_secure/is_safe_mode at their last value so the
                # offline check at 180s takes over without a false-positive
                # Maintenance window.
                #
                # DEEP-PARK EXCEPTION: a car that has completed a parking
                # maneuver and is sitting idle (is_parked=True) stops emitting
                # Type 0x1f *entirely* — not stretched to ~125s, but gone.
                # This is normal controller behaviour for a deeply parked car,
                # not maintenance. It is indistinguishable from HW VID F by
                # Type 0x1f silence alone, so we use is_parked as the
                # discriminator: while the car is parked we HOLD the last
                # is_secure/safe/watchdog values rather than deriving
                # maintenance. Genuine maintenance on a parked car is
                # accompanied by the car being recalled (motion change clears
                # is_parked, Type 0x1f resumes) or the controller going fully
                # silent (offline check at 180s). Verified 2026-05-18: Car 2
                # parked at F31, 0 Type 0x1f in 32s while 0x22/0x20/0xff/0xd9/
                # 0x38 all flowed — falsely flagged maintenance for hours.
                last_t1f = state.last_type1f_time.get(car_id, 0)
                t1f_silent = (last_t1f > 0
                              and current_time - last_t1f > MAINTENANCE_TIMEOUT_SECONDS)
                other_packets_alive = time_since_last < (MAINTENANCE_TIMEOUT_SECONDS / 2)
                # `is_parked` only latches if the sniffer *observed* the parking
                # maneuver; a car that was already stationary at sniffer start
                # never sets it. So also treat a steady-state idle car (stopped,
                # doors closed, no assignment) as deep-parked — this is what a
                # deeply idle car looks like regardless of when we started
                # watching, and it's the population that legitimately stops
                # beaconing Type 0x1f. Maintenance/safe-mode present differently
                # (Type 0x1f bit changes while still flowing, or full silence →
                # offline at 180s).
                # A deeply parked car often stops sending Type 0x20 too, so
                # `door` may sit at "unknown" indefinitely — don't require
                # door=="closed". The discriminator is: stopped, no service
                # assignment, and the door is NOT actively cycling (a serving
                # car shows open/opening/closing). closed OR unknown both
                # qualify as "not doing anything".
                pub = state.last_published_state.get(car_id, {})
                steady_idle = (pub.get("motion") == "stopped"
                               and pub.get("service_direction") in (None, "none")
                               and pub.get("door") not in ("open", "opening", "closing"))
                deep_parked = state.is_parked[car_id] or steady_idle
                # For the deep-park branch we also accept "never seen Type 0x1f"
                # (last_t1f == 0). After a sniffer restart a car that has been
                # parked the whole time never re-sends Type 0x1f, so last_t1f
                # stays 0 forever — without this it would be stuck not-secure.
                t1f_quiet = t1f_silent or (last_t1f == 0)

                if t1f_silent and other_packets_alive and not deep_parked:
                    if (state.is_secure[car_id] or state.safe_mode[car_id] or state.is_watchdog[car_id]
                            or state.is_fire_recall[car_id] or state.is_firefighter[car_id]):
                        state.is_secure[car_id] = False
                        state.safe_mode[car_id] = False
                        state.is_watchdog[car_id] = False
                        state.is_fire_recall[car_id] = False
                        state.is_firefighter[car_id] = False
                        # is_maintenance derives: NOT secure AND NOT safe AND NOT IS
                        new_maintenance = not state.independent_service[car_id]
                        state.is_maintenance[car_id] = new_maintenance
                        last_state = state.last_published_state.get(car_id)
                        if last_state:
                            last_state['is_maintenance'] = new_maintenance
                            last_state['is_secure'] = False
                            last_state['is_safe_mode'] = False
                            last_state['is_watchdog'] = False
                            last_state['is_fire_recall'] = False
                            last_state['is_firefighter'] = False
                            topic = f"elevator/car{car_id}/status"
                            mqtt_client.publish(topic, json.dumps(last_state), retain=True)
                        label = "MAINTENANCE" if new_maintenance else "INDEPENDENT (T1f silent)"
                        print(f"Car {car_id}: {label} "
                              f"(no Type 0x1f for {int(current_time-last_t1f)}s, "
                              f"other packets {int(time_since_last)}s old)")

                elif t1f_quiet and other_packets_alive and deep_parked \
                        and not state.independent_service[car_id]:
                    # Deep-parked + Type 0x1f-silent + alive on other streams =
                    # operational car that simply stopped beaconing because it's
                    # idle. Assert the secure/operational state positively so a
                    # sniffer restart (which loses the last is_secure) doesn't
                    # leave a parked car stuck at is_secure=False / ambiguous.
                    # Safe mode and watchdog both REQUIRE a live Type 0x1f bit
                    # to be true, so their absence here is correct. IS is
                    # authoritative from Type 0x1e and is excluded above.
                    if (not state.is_secure[car_id]
                            or state.is_maintenance[car_id]
                            or state.safe_mode[car_id]
                            or state.is_watchdog[car_id]):
                        state.is_secure[car_id] = True
                        state.is_maintenance[car_id] = False
                        state.safe_mode[car_id] = False
                        state.is_watchdog[car_id] = False
                        state.is_fire_recall[car_id] = False
                        state.is_firefighter[car_id] = False
                        last_state = state.last_published_state.get(car_id)
                        if last_state:
                            last_state['is_secure'] = True
                            last_state['is_maintenance'] = False
                            last_state['is_safe_mode'] = False
                            last_state['is_watchdog'] = False
                            last_state['is_fire_recall'] = False
                            last_state['is_firefighter'] = False
                            topic = f"elevator/car{car_id}/status"
                            mqtt_client.publish(topic, json.dumps(last_state), retain=True)
                        print(f"Car {car_id}: SECURE held (deep-parked, "
                              f"no Type 0x1f for {int(current_time-last_t1f)}s, "
                              f"other packets {int(time_since_last)}s old)")

        except Exception as e:
            print(f"Error in stale check thread: {e}", file=sys.stderr)


# ═══════════════════════════════════════════════════════════════════════════
# MQTT Connection Handler
# ═══════════════════════════════════════════════════════════════════════════

def on_connect(client, userdata, flags, rc):
    """MQTT connection callback."""
    if rc == 0:
        print(f"Connected to MQTT broker at {MQTT_BROKER}:{MQTT_PORT}")
        # Initialize pending topics with empty state
        publish_pending_hall_calls()
    else:
        print(f"Failed to connect to MQTT broker. Return code: {rc}", file=sys.stderr)
        sys.exit(1)


# ═══════════════════════════════════════════════════════════════════════════
# Main Program
# ═══════════════════════════════════════════════════════════════════════════

def main():
    """
    Main entry point for the elevator sniffer.
    """
    global mqtt_client

    # Verify root privileges
    if os.geteuid() != 0:
        print("ERROR: This script requires root privileges. Run with sudo.", file=sys.stderr)
        sys.exit(1)

    # Initialize MQTT client
    mqtt_client = mqtt.Client()
    mqtt_client.on_connect = on_connect

    if MQTT_USERNAME and MQTT_PASSWORD:
        mqtt_client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
        print(f"Using MQTT authentication for user: {MQTT_USERNAME}")

    try:
        mqtt_client.connect(MQTT_BROKER, MQTT_PORT, 60)
        mqtt_client.loop_start()
    except Exception as e:
        print(f"Failed to connect to MQTT broker: {e}", file=sys.stderr)
        sys.exit(1)

    # Seed Type 0x7c timestamps for all cars so independent service detection
    # works even for cars already on independent service at startup
    now = time.time()
    for car_id in [1, 2, 3, 4]:
        state.last_type7c_time[car_id] = now

    # Clear any stale retained hall call messages from previous session
    for bank in [1, 2]:
        for direction in ["up", "down"]:
            publish_hall_calls(bank, direction)
    print("Cleared retained hall call messages")

    print(f"Starting packet capture on interface {INTERFACE}...")
    print("Press Ctrl+C to stop\n")

    # Start background thread to check for stale elevator data
    stale_check_thread = threading.Thread(target=check_stale_elevators, daemon=True)
    stale_check_thread.start()

    # Start background thread to check pending hall calls for door open
    pending_check_thread = threading.Thread(target=check_pending_hall_calls, daemon=True)
    pending_check_thread.start()

    # Start background thread to check pending selections for door open
    pending_sel_thread = threading.Thread(target=check_pending_selections, daemon=True)
    pending_sel_thread.start()

    # Start background thread for feed quality monitoring
    feed_quality_thread = threading.Thread(target=publish_feed_quality, daemon=True)
    feed_quality_thread.start()

    try:
        sniff(iface=INTERFACE, prn=process_packet, store=False)
    except KeyboardInterrupt:
        print("\nStopping packet capture...")
    except Exception as e:
        print(f"Error during packet capture: {e}", file=sys.stderr)
    finally:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
        print("Disconnected from MQTT broker")


if __name__ == "__main__":
    main()
