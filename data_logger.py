#!/usr/bin/env python3
"""
Elevator Data Logger
====================
Subscribes to elevator MQTT topics and stores time-series data in InfluxDB
for analytics and historical tracking.

Tracks:
- Floor changes and travel patterns
- Trip duration and distance
- Door cycle times
- Motion state transitions
- Elevator availability/uptime
"""

import os
import sys
import json
import time
from datetime import datetime
from typing import Dict, Optional
import paho.mqtt.client as mqtt
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

# =============================================================================
# Configuration Loading
# =============================================================================

def normalize_url(url):
    """Add https:// prefix if no protocol specified"""
    if url and not url.startswith(('http://', 'https://')):
        return f'https://{url}'
    return url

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
        "influxdb": {
            "url": "http://influxdb:8086",
            "token": "my-super-secret-auth-token",
            "org": "elevator",
            "bucket": "elevator_data"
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

# MQTT Settings (from config file)
MQTT_BROKER = config.get("mqtt", {}).get("broker", "localhost")
MQTT_PORT = config.get("mqtt", {}).get("port", 1883)
MQTT_USERNAME = config.get("mqtt", {}).get("username", "")
MQTT_PASSWORD = config.get("mqtt", {}).get("password", "")

# InfluxDB Settings (from config file)
INFLUXDB_URL = normalize_url(config.get("influxdb", {}).get("url", "http://influxdb:8086"))
INFLUXDB_TOKEN = config.get("influxdb", {}).get("token", "my-super-secret-auth-token")
INFLUXDB_ORG = config.get("influxdb", {}).get("org", "elevator")
INFLUXDB_BUCKET = config.get("influxdb", {}).get("bucket", "elevator_data")

# =============================================================================
# Global State
# =============================================================================

# Track previous state for each elevator to calculate metrics
elevator_state: Dict[int, dict] = {}

# Track when trips start (motion becomes 'moving') for accurate duration calculation
trip_start_state: Dict[int, dict] = {}

# Track last stop floor for each elevator to create stop-to-stop pairs
last_stop_floor: Dict[int, int] = {}

# Track last logged stop floor to prevent duplicate logging at same floor
last_logged_stop_floor: Dict[int, int] = {}

# Track state entry times for transition duration analytics
state_entry_times: Dict[int, Dict[str, float]] = {}

# Track whether we've seen the first floor change since motion started (for startup delay)
awaiting_first_floor_change: Dict[int, float] = {}  # car_id -> motion_start_time

# Track hall call state per bank/direction (for detecting changes)
# Key: (bank, direction), Value: set of floors
hall_call_state: Dict[tuple, set] = {}

# Track hall call timestamps for wait time calculation
# Key: (bank, direction, floor), Value: timestamp when call was made
hall_call_timestamps: Dict[tuple, float] = {}

# Track floor selection state per car (for detecting changes)
# Key: car_id, Value: set of floors
floor_selection_state: Dict[int, set] = {}

# Track door retry sequences per car
# A retry sequence is when the door tries to open, aborts (opening→closed), and tries again
# Key: car_id, Value: dict with sequence state
door_retry_state: Dict[int, dict] = {}
# Structure: {
#     'floor': int,           # Floor where sequence is happening
#     'sequence_start': float, # Timestamp when sequence started
#     'last_abort_time': float, # When last opening→closed happened
#     'retry_count': int,      # Number of aborts (opening→closed without reaching open)
# }

# InfluxDB client
influx_client = None
write_api = None


# =============================================================================
# Data Processing Functions
# =============================================================================

def calculate_trip_metrics(car_id: int, current_state: dict, previous_state: dict) -> dict:
    """
    Calculate trip metrics when an elevator completes a trip.

    Returns dict with:
    - floors_traveled: Number of floors moved
    - trip_duration: Time in seconds
    - avg_speed: Floors per minute
    - start_floor: Floor where trip started
    - end_floor: Floor where trip ended
    """
    metrics = {}

    if previous_state and current_state.get('floor') and previous_state.get('floor'):
        # Calculate floors traveled
        floor_diff = abs(current_state['floor'] - previous_state['floor'])

        # Calculate duration if we have timestamps
        if 'timestamp' in previous_state and 'timestamp' in current_state:
            duration = current_state['timestamp'] - previous_state['timestamp']

            if duration > 0 and floor_diff > 0:
                metrics['floors_traveled'] = floor_diff
                metrics['trip_duration'] = duration
                metrics['avg_speed'] = (floor_diff / duration) * 60  # floors per minute
                metrics['start_floor'] = previous_state['floor']
                metrics['end_floor'] = current_state['floor']

    return metrics


def process_elevator_data(car_id: int, status: dict):
    """
    Process elevator status update and write to InfluxDB.

    Args:
        car_id: Elevator car number (1-4)
        status: Status dict with floor, motion, direction, door
    """
    current_time = time.time()
    timestamp = datetime.utcnow()

    # Add timestamp to status
    status['timestamp'] = current_time

    # Get previous state
    prev_state = elevator_state.get(car_id, {})

    # Write raw status data
    point = Point("elevator_status") \
        .tag("car_id", str(car_id)) \
        .field("floor", status.get('floor', 0)) \
        .field("motion", status.get('motion', 'unknown')) \
        .field("direction", status.get('direction', 'none') or 'none') \
        .field("door", status.get('door', 'unknown')) \
        .field("independent_service", status.get('is_independent_service', False)) \
        .field("safe_mode", status.get('is_safe_mode', False)) \
        .field("secure", status.get('is_secure', False)) \
        .field("maintenance", status.get('is_maintenance', False)) \
        .field("watchdog", status.get('is_watchdog', False)) \
        .field("fire_recall", status.get('is_fire_recall', False)) \
        .field("firefighter", status.get('is_firefighter', False)) \
        .time(timestamp)

    write_api.write(bucket=INFLUXDB_BUCKET, record=point)

    # Track motion state changes and transition durations
    if prev_state.get('motion') != status.get('motion'):
        # Log the state change
        point = Point("motion_change") \
            .tag("car_id", str(car_id)) \
            .field("from_state", prev_state.get('motion', 'unknown')) \
            .field("to_state", status.get('motion', 'unknown')) \
            .time(timestamp)

        write_api.write(bucket=INFLUXDB_BUCKET, record=point)

        # Track transition duration for behavioral analysis
        if car_id in state_entry_times and 'motion' in state_entry_times[car_id]:
            prev_motion = prev_state.get('motion', 'unknown')
            duration = current_time - state_entry_times[car_id]['motion']

            # Log all durations (including outliers) for analytics visibility.
            # Outlier filtering is done at query time by the predictor/analytics API.
            point = Point("state_duration") \
                .tag("car_id", str(car_id)) \
                .tag("state", prev_motion) \
                .tag("floor", str(status.get('floor', 0))) \
                .field("duration", duration) \
                .field("transition_to", status.get('motion', 'unknown')) \
                .time(timestamp)

            write_api.write(bucket=INFLUXDB_BUCKET, record=point)

        # Record entry time for new state
        if car_id not in state_entry_times:
            state_entry_times[car_id] = {}
        state_entry_times[car_id]['motion'] = current_time

        # Track when trip starts (motion becomes 'moving')
        if status.get('motion') == 'moving' and prev_state.get('motion') != 'moving':
            # Save the state when elevator started moving
            trip_start_state[car_id] = status.copy()

            # Log startup delay: time from last non-moving status to first moving status
            # This captures brake release + motor engagement time (~1.5-2.0s typically)
            prev_ts = prev_state.get('timestamp')
            if prev_ts and prev_ts > 0:
                startup_delay = current_time - prev_ts
                if 0.1 < startup_delay < 10.0:  # sanity: 0.1s to 10s
                    point = Point("startup_delay") \
                        .tag("car_id", str(car_id)) \
                        .field("delay", round(startup_delay, 3)) \
                        .field("from_state", prev_state.get('motion', 'unknown')) \
                        .field("floor", status.get('floor', 0)) \
                        .time(timestamp)
                    write_api.write(bucket=INFLUXDB_BUCKET, record=point)

            # Mark that we're waiting for the first floor change to measure acceleration
            awaiting_first_floor_change[car_id] = current_time

        # Track actual floor stops (when elevator stops moving at a floor)
        # This is different from floor_change which logs every floor passed through
        # FIX: Only log once per floor stop by checking if we've already logged this floor
        if status.get('motion') in ('stopped', 'leveling', 'aligning') and \
           prev_state.get('motion') in ('moving', 'slowing') and \
           status.get('floor') is not None:
            current_floor = status.get('floor')

            # Only log if this is a different floor than the last logged stop
            if last_logged_stop_floor.get(car_id) != current_floor:
                # Check if this is a parking stop (using is_parking flag from decoder)
                is_parked = status.get('is_parking', False)

                # Elevator stopped at this floor
                stop_type = "parked" if is_parked else "stopped"
                print(f"Car {car_id} {stop_type} at floor {current_floor}")

                point = Point("floor_stop") \
                    .tag("car_id", str(car_id)) \
                    .tag("is_parked", str(is_parked)) \
                    .field("floor", current_floor) \
                    .field("from_floor", prev_state.get('floor', 0)) \
                    .time(timestamp)

                write_api.write(bucket=INFLUXDB_BUCKET, record=point)

                # Track stop-to-stop pairs (actual trip origin → destination)
                if car_id in last_stop_floor:
                    # We have a previous stop, create a trip pair
                    print(f"Car {car_id} trip pair: {last_stop_floor[car_id]} → {current_floor}")
                    point = Point("trip_pair") \
                        .tag("car_id", str(car_id)) \
                        .tag("is_parked", str(is_parked)) \
                        .field("from_floor", last_stop_floor[car_id]) \
                        .field("to_floor", current_floor) \
                        .time(timestamp)

                    write_api.write(bucket=INFLUXDB_BUCKET, record=point)
                else:
                    print(f"Car {car_id} first stop recorded at floor {current_floor}")

                # Update last stop floor
                last_stop_floor[car_id] = current_floor
                last_logged_stop_floor[car_id] = current_floor
            else:
                print(f"Car {car_id} already logged stop at floor {current_floor}, skipping duplicate")

        # Reset the logged stop floor when elevator starts moving again
        if status.get('motion') == 'moving' and prev_state.get('motion') != 'moving':
            last_logged_stop_floor.pop(car_id, None)

    # Track floor changes
    if prev_state.get('floor') != status.get('floor') and status.get('floor') is not None:
        # Measure acceleration time: time from motion=moving to first floor change
        if car_id in awaiting_first_floor_change:
            accel_time = current_time - awaiting_first_floor_change[car_id]
            if 0.1 < accel_time < 15.0:  # sanity check
                point = Point("acceleration_time") \
                    .tag("car_id", str(car_id)) \
                    .field("duration", round(accel_time, 3)) \
                    .field("floor", status.get('floor', 0)) \
                    .time(timestamp)
                write_api.write(bucket=INFLUXDB_BUCKET, record=point)
            del awaiting_first_floor_change[car_id]

        # Floor changed - log it
        point = Point("floor_change") \
            .tag("car_id", str(car_id)) \
            .field("from_floor", prev_state.get('floor', 0)) \
            .field("to_floor", status.get('floor', 0)) \
            .field("direction", status.get('direction', 'none') or 'none') \
            .time(timestamp)

        write_api.write(bucket=INFLUXDB_BUCKET, record=point)

        # Check for abandoned door retry sequence (car moved before door opened)
        if car_id in door_retry_state and door_retry_state[car_id].get('retry_count', 0) > 0:
            retry = door_retry_state[car_id]
            if retry.get('sequence_start'):
                total_duration = current_time - retry['sequence_start']
                point = Point("door_retry_sequence") \
                    .tag("car_id", str(car_id)) \
                    .tag("floor", str(retry.get('floor', 0))) \
                    .tag("outcome", "abandoned") \
                    .field("retry_count", retry['retry_count']) \
                    .field("total_duration", total_duration) \
                    .time(timestamp)
                write_api.write(bucket=INFLUXDB_BUCKET, record=point)
                print(f"Car {car_id} F{retry.get('floor')}: door retry sequence ABANDONED, {retry['retry_count']} retries in {total_duration:.1f}s")
            door_retry_state[car_id] = {}

    # Calculate trip metrics when elevator stops moving
    # Clear acceleration tracking if car stopped without a floor change
    if status.get('motion') != 'moving' and car_id in awaiting_first_floor_change:
        del awaiting_first_floor_change[car_id]

    # This is separate from floor changes - trip ends when motion changes, not when floor changes
    if status.get('motion') != 'moving' and prev_state.get('motion') == 'moving' and car_id in trip_start_state:
        metrics = calculate_trip_metrics(car_id, status, trip_start_state[car_id])

        if metrics:
            # Clear trip start state after calculating metrics
            trip_start_state.pop(car_id, None)

            # Write trip data
            point = Point("trip") \
                .tag("car_id", str(car_id)) \
                .field("floors_traveled", metrics['floors_traveled']) \
                .field("trip_duration", metrics['trip_duration']) \
                .field("avg_speed", metrics['avg_speed']) \
                .field("start_floor", metrics['start_floor']) \
                .field("end_floor", metrics['end_floor']) \
                .time(timestamp)

            write_api.write(bucket=INFLUXDB_BUCKET, record=point)

    # Track door cycles and durations
    if prev_state.get('door') != status.get('door'):
        point = Point("door_change") \
            .tag("car_id", str(car_id)) \
            .field("from_state", prev_state.get('door', 'unknown')) \
            .field("to_state", status.get('door', 'unknown')) \
            .time(timestamp)

        write_api.write(bucket=INFLUXDB_BUCKET, record=point)

        # Track door state duration for behavioral analysis
        if car_id in state_entry_times and 'door' in state_entry_times[car_id]:
            prev_door = prev_state.get('door', 'unknown')
            duration = current_time - state_entry_times[car_id]['door']

            # Log all durations (including outliers) for analytics visibility.
            # Outlier filtering is done at query time by the predictor/analytics API.
            point = Point("state_duration") \
                .tag("car_id", str(car_id)) \
                .tag("state", f"door_{prev_door}") \
                .tag("floor", str(status.get('floor', 0))) \
                .field("duration", duration) \
                .field("transition_to", f"door_{status.get('door', 'unknown')}") \
                .time(timestamp)

            write_api.write(bucket=INFLUXDB_BUCKET, record=point)

        # Record entry time for new door state
        if car_id not in state_entry_times:
            state_entry_times[car_id] = {}
        state_entry_times[car_id]['door'] = current_time

        # Calculate door cycle time (open -> closed or closed -> open)
        if 'timestamp' in prev_state:
            cycle_time = current_time - prev_state['timestamp']

            if cycle_time < 300:  # Only log if less than 5 minutes (reasonable)
                point = Point("door_cycle") \
                    .tag("car_id", str(car_id)) \
                    .field("cycle_time", cycle_time) \
                    .field("cycle_type", f"{prev_state.get('door', 'unknown')}_to_{status.get('door', 'unknown')}") \
                    .time(timestamp)

                write_api.write(bucket=INFLUXDB_BUCKET, record=point)

        # =================================================================
        # Door Retry Sequence Detection
        # =================================================================
        # A retry sequence is when door tries to open, aborts (opening→closed),
        # and tries again. We track these to identify problematic floors/cars.

        floor = status.get('floor', 0)
        prev_door = prev_state.get('door', 'unknown')
        curr_door = status.get('door', 'unknown')

        # Initialize retry state for this car if needed
        if car_id not in door_retry_state:
            door_retry_state[car_id] = {}

        retry = door_retry_state[car_id]

        # Case 1: Door starts opening (closed → opening)
        if prev_door == 'closed' and curr_door == 'opening':
            if (retry.get('floor') == floor and
                retry.get('last_abort_time') and
                current_time - retry['last_abort_time'] < 5.0):
                # This is a retry - door is trying again within 5s of last abort
                # Don't reset, just continue tracking
                pass
            else:
                # Start new potential sequence
                door_retry_state[car_id] = {
                    'floor': floor,
                    'sequence_start': current_time,
                    'last_abort_time': None,
                    'retry_count': 0,
                }

        # Case 2: Door aborts (opening → closed without reaching open)
        elif prev_door == 'opening' and curr_door == 'closed':
            if retry.get('floor') == floor and retry.get('sequence_start'):
                # This is an abort - increment retry count
                retry['retry_count'] = retry.get('retry_count', 0) + 1
                retry['last_abort_time'] = current_time

        # Case 3: Door successfully opens (opening → open or closed → open)
        elif curr_door == 'open' and prev_door in ('opening', 'closed'):
            if retry.get('floor') == floor and retry.get('retry_count', 0) > 0:
                # Sequence completed with retries - log it
                total_duration = current_time - retry['sequence_start']
                point = Point("door_retry_sequence") \
                    .tag("car_id", str(car_id)) \
                    .tag("floor", str(floor)) \
                    .tag("outcome", "completed") \
                    .field("retry_count", retry['retry_count']) \
                    .field("total_duration", total_duration) \
                    .time(timestamp)
                write_api.write(bucket=INFLUXDB_BUCKET, record=point)
                print(f"Car {car_id} F{floor}: door retry sequence completed, {retry['retry_count']} retries in {total_duration:.1f}s")
            # Reset state
            door_retry_state[car_id] = {}

    # Track service mode transitions (independent service, safe mode, and offline)
    prev_independent = prev_state.get('is_independent_service', False)
    curr_independent = status.get('is_independent_service', False)
    prev_safe_mode = prev_state.get('is_safe_mode', False)
    curr_safe_mode = status.get('is_safe_mode', False)
    prev_offline = prev_state.get('motion') == 'offline'
    curr_offline = status.get('motion') == 'offline'

    if prev_independent != curr_independent:
        mode = "independent" if curr_independent else "normal"
        point = Point("service_mode_change") \
            .tag("car_id", str(car_id)) \
            .tag("mode", mode) \
            .field("independent_service", curr_independent) \
            .field("floor", status.get('floor', 0)) \
            .time(timestamp)
        write_api.write(bucket=INFLUXDB_BUCKET, record=point)
        print(f"Car {car_id} service mode -> {mode}")

    if prev_safe_mode != curr_safe_mode:
        mode = "safe_mode" if curr_safe_mode else "operational"
        point = Point("service_mode_change") \
            .tag("car_id", str(car_id)) \
            .tag("mode", mode) \
            .field("safe_mode", curr_safe_mode) \
            .field("floor", status.get('floor', 0)) \
            .time(timestamp)
        write_api.write(bucket=INFLUXDB_BUCKET, record=point)
        print(f"Car {car_id} service mode -> {mode}")

    prev_maintenance = prev_state.get('is_maintenance', False)
    curr_maintenance = status.get('is_maintenance', False)
    if prev_maintenance != curr_maintenance:
        mode = "maintenance" if curr_maintenance else "maintenance_cleared"
        point = Point("service_mode_change") \
            .tag("car_id", str(car_id)) \
            .tag("mode", mode) \
            .field("maintenance", curr_maintenance) \
            .field("floor", status.get('floor', 0)) \
            .time(timestamp)
        write_api.write(bucket=INFLUXDB_BUCKET, record=point)
        print(f"Car {car_id} service mode -> {mode}")

    for flag in ("fire_recall", "firefighter"):
        curr_fire = status.get(f"is_{flag}", False)
        if prev_state.get(f"is_{flag}", False) != curr_fire:
            mode = flag if curr_fire else f"{flag}_cleared"
            point = Point("service_mode_change") \
                .tag("car_id", str(car_id)) \
                .tag("mode", mode) \
                .field(flag, curr_fire) \
                .field("floor", status.get('floor', 0)) \
                .time(timestamp)
            write_api.write(bucket=INFLUXDB_BUCKET, record=point)
            print(f"Car {car_id} service mode -> {mode}")

    prev_watchdog = prev_state.get('is_watchdog', False)
    curr_watchdog = status.get('is_watchdog', False)
    if prev_watchdog != curr_watchdog:
        mode = "watchdog" if curr_watchdog else "watchdog_cleared"
        point = Point("service_mode_change") \
            .tag("car_id", str(car_id)) \
            .tag("mode", mode) \
            .field("watchdog", curr_watchdog) \
            .field("floor", status.get('floor', 0)) \
            .time(timestamp)
        write_api.write(bucket=INFLUXDB_BUCKET, record=point)
        print(f"Car {car_id} service mode -> {mode}")

    if prev_offline != curr_offline:
        mode = "offline" if curr_offline else "online"
        point = Point("service_mode_change") \
            .tag("car_id", str(car_id)) \
            .tag("mode", mode) \
            .field("offline", curr_offline) \
            .field("floor", status.get('floor', 0)) \
            .time(timestamp)
        write_api.write(bucket=INFLUXDB_BUCKET, record=point)
        print(f"Car {car_id} service mode -> {mode}")

    # Update state
    elevator_state[car_id] = status.copy()

    print(f"Logged data for Car {car_id}: Floor {status.get('floor', '?')} | "
          f"Motion: {status.get('motion', 'unknown')} | Door: {status.get('door', 'unknown')}")


def process_hall_call(data: dict):
    """
    Process and log hall call data to InfluxDB.

    Args:
        data: Hall call message containing:
            - bank: Bank number (1 or 2)
            - floor: Floor number where hall was called
            - direction: "up" or "down"
            - source: Detection method ('0x06' for UP, '0x08' for DOWN)
            - timestamp: Unix timestamp when detected
    """
    try:
        bank = data.get('bank')
        floor = data.get('floor')
        direction = data.get('direction', 'unknown')
        source = data.get('source')
        timestamp = data.get('timestamp', time.time())

        # Convert timestamp to datetime for InfluxDB
        timestamp = int(timestamp * 1e9)  # Convert to nanoseconds

        # Log hall call to InfluxDB
        point = Point("hall_call") \
            .tag("bank", str(bank)) \
            .tag("direction", direction) \
            .tag("source", source) \
            .field("floor", floor) \
            .time(timestamp)

        write_api.write(bucket=INFLUXDB_BUCKET, record=point)

        print(f"Hall call logged: Floor {floor} {direction.upper()} (Bank {bank}, {source})")

    except Exception as e:
        print(f"Error processing hall call: {e}", file=sys.stderr)


def process_hall_call_state(bank: int, direction: str, floors: list):
    """
    Process hall call state update from retained MQTT topic.
    Detects added floors (new calls) and removed floors (served calls).
    Logs call events and calculates wait time for served calls.

    Args:
        bank: Bank number (1 or 2)
        direction: "up" or "down"
        floors: List of currently active floor numbers
    """
    try:
        key = (bank, direction)
        current_floors = set(floors)
        prev_floors = hall_call_state.get(key, set())
        current_time = time.time()
        timestamp_ns = int(current_time * 1e9)  # nanoseconds for InfluxDB

        # Detect newly added floors (new hall calls)
        added_floors = current_floors - prev_floors

        # Log each added floor as an individual event and track timestamp
        for floor in sorted(added_floors):
            # Record when this call was made
            call_key = (bank, direction, floor)
            hall_call_timestamps[call_key] = current_time

            point = Point("hall_call") \
                .tag("bank", str(bank)) \
                .tag("direction", direction) \
                .field("floor", floor) \
                .time(timestamp_ns)

            write_api.write(bucket=INFLUXDB_BUCKET, record=point)
            print(f"Hall call logged: Floor {floor} {direction.upper()} (Bank {bank})")

        # Detect removed floors (served hall calls)
        served_floors = prev_floors - current_floors

        # Log each served floor with wait time
        for floor in sorted(served_floors):
            call_key = (bank, direction, floor)
            call_time = hall_call_timestamps.pop(call_key, None)

            if call_time:
                wait_time = current_time - call_time

                point = Point("hall_call_served") \
                    .tag("bank", str(bank)) \
                    .tag("direction", direction) \
                    .field("floor", floor) \
                    .field("wait_time", wait_time) \
                    .time(timestamp_ns)

                write_api.write(bucket=INFLUXDB_BUCKET, record=point)
                print(f"Hall call served: Floor {floor} {direction.upper()} (Bank {bank}) - Wait: {wait_time:.1f}s")

        # Update state
        hall_call_state[key] = current_floors

    except Exception as e:
        print(f"Error processing hall call state: {e}", file=sys.stderr)


def process_floor_selection_state(car_id: int, floors: list):
    """
    Process floor selection state update from retained MQTT topic.
    Detects added floors and logs each as an individual event.

    Args:
        car_id: Car number (1-4)
        floors: List of currently selected floor numbers
    """
    try:
        current_floors = set(floors)
        prev_floors = floor_selection_state.get(car_id, set())

        # Detect newly added floors
        added_floors = current_floors - prev_floors

        # Log each added floor as an individual event
        timestamp = int(time.time() * 1e9)  # nanoseconds
        for floor in sorted(added_floors):
            point = Point("floor_selection") \
                .tag("car_id", str(car_id)) \
                .field("floor", floor) \
                .time(timestamp)

            write_api.write(bucket=INFLUXDB_BUCKET, record=point)
            print(f"Floor selection logged: Car {car_id} -> Floor {floor}")

        # Update state
        floor_selection_state[car_id] = current_floors

    except Exception as e:
        print(f"Error processing floor selection state: {e}", file=sys.stderr)


# =============================================================================
# MQTT Handlers
# =============================================================================

def on_connect(client, userdata, flags, rc):
    """MQTT connection callback."""
    if rc == 0:
        print(f"Connected to MQTT broker at {MQTT_BROKER}:{MQTT_PORT}")

        # Subscribe to all elevator topics
        client.subscribe("elevator/+/status")
        client.subscribe("elevator/+/selections")
        client.subscribe("elevator/bank1/halls/up")
        client.subscribe("elevator/bank1/halls/down")
        client.subscribe("elevator/bank2/halls/up")
        client.subscribe("elevator/bank2/halls/down")
        client.subscribe("elevator/hall_call")  # Legacy topic
        print("Subscribed to elevator status, selections, and hall call topics")
    else:
        print(f"Failed to connect to MQTT broker. Return code: {rc}", file=sys.stderr)
        sys.exit(1)


def on_message(client, userdata, msg):
    """MQTT message callback."""
    try:
        # Parse message
        data = json.loads(msg.payload.decode())

        # Extract topic info
        topic_parts = msg.topic.split('/')
        if len(topic_parts) >= 2 and topic_parts[0] == 'elevator':

            # Handle legacy hall call messages (elevator/hall_call)
            if topic_parts[1] == 'hall_call':
                process_hall_call(data)

            # Handle hall call state topics (elevator/bank{N}/halls/{up,down})
            elif topic_parts[1].startswith('bank') and len(topic_parts) >= 4:
                bank = int(topic_parts[1].replace('bank', ''))
                direction = topic_parts[3]  # "up" or "down"
                # Handle new format {"floors": [...], "timestamp": ...} or old format [...]
                if isinstance(data, dict):
                    floors = data.get("floors", [])
                else:
                    floors = data if isinstance(data, list) else []
                process_hall_call_state(bank, direction, floors)

            # Handle floor selection topics (elevator/car{N}/selections)
            elif len(topic_parts) >= 3 and topic_parts[2] == 'selections':
                car_id = int(topic_parts[1].replace('car', ''))
                floors = data if isinstance(data, list) else []
                process_floor_selection_state(car_id, floors)

            # Handle elevator status messages (elevator/car{N}/status)
            elif topic_parts[1].startswith('car') and len(topic_parts) >= 3 and topic_parts[2] == 'status':
                car_id = int(topic_parts[1].replace('car', ''))
                process_elevator_data(car_id, data)

    except Exception as e:
        print(f"Error processing message: {e}", file=sys.stderr)


def on_disconnect(client, userdata, rc):
    """MQTT disconnect callback."""
    print(f"Disconnected from MQTT broker (rc={rc})")


# =============================================================================
# Main
# =============================================================================

def main():
    """Main entry point."""
    global influx_client, write_api

    print("=" * 60)
    print("Elevator Data Logger")
    print("=" * 60)
    print(f"MQTT Broker: {MQTT_BROKER}:{MQTT_PORT}")
    print(f"InfluxDB: {INFLUXDB_URL}")
    print(f"Organization: {INFLUXDB_ORG}")
    print(f"Bucket: {INFLUXDB_BUCKET}")
    print("=" * 60)

    # Initialize InfluxDB client
    try:
        influx_client = InfluxDBClient(
            url=INFLUXDB_URL,
            token=INFLUXDB_TOKEN,
            org=INFLUXDB_ORG
        )
        write_api = influx_client.write_api(write_options=SYNCHRONOUS)
        print("Connected to InfluxDB")
    except Exception as e:
        print(f"Failed to connect to InfluxDB: {e}", file=sys.stderr)
        sys.exit(1)

    # Initialize MQTT client
    mqtt_client = mqtt.Client()
    mqtt_client.on_connect = on_connect
    mqtt_client.on_message = on_message
    mqtt_client.on_disconnect = on_disconnect

    # Set authentication if provided
    if MQTT_USERNAME and MQTT_PASSWORD:
        mqtt_client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
        print(f"Using MQTT authentication for user: {MQTT_USERNAME}")

    # Connect to MQTT broker
    try:
        mqtt_client.connect(MQTT_BROKER, MQTT_PORT, 60)
    except Exception as e:
        print(f"Failed to connect to MQTT broker: {e}", file=sys.stderr)
        sys.exit(1)

    print("\nData logger started. Waiting for elevator data...")
    print("Press Ctrl+C to stop\n")

    # Start MQTT loop
    try:
        mqtt_client.loop_forever()
    except KeyboardInterrupt:
        print("\nStopping data logger...")
    finally:
        mqtt_client.disconnect()
        influx_client.close()
        print("Data logger stopped")


if __name__ == "__main__":
    main()
