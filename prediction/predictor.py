#!/usr/bin/env python3
"""
Elevator Dispatch Predictor
===========================
Predicts which elevator will be dispatched to answer hall calls
and estimates time to arrival.

Subscribes to MQTT topics for elevator state and hall calls,
runs prediction logic, and publishes predictions.

Usage: python3 predictor.py
"""

import os
import sys
import json
import time
import copy
import math
from pathlib import Path
import paho.mqtt.client as mqtt
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, field, asdict
from datetime import datetime
from collections import defaultdict

# InfluxDB client (optional - graceful degradation if not available)
try:
    from influxdb_client import InfluxDBClient, Point
    from influxdb_client.client.write_api import SYNCHRONOUS
    INFLUXDB_AVAILABLE = True
except ImportError:
    INFLUXDB_AVAILABLE = False
    print("InfluxDB client not available - predictions will only be logged to JSONL")

# ML Predictor (optional - graceful degradation if not available)
try:
    from ml_predictor import MLPredictor
    ML_AVAILABLE = True
except ImportError:
    ML_AVAILABLE = False
    MLPredictor = None
    print("ML predictor not available - using ETA-first only")


# ═══════════════════════════════════════════════════════════════════════════
# Configuration
# ═══════════════════════════════════════════════════════════════════════════

def load_config():
    """Load configuration from shared volume."""
    config_file = os.getenv('CONFIG_FILE', '/config/settings.json')
    default_config = {
        "mqtt": {
            "broker": "localhost",
            "port": 1883,
            "username": "",
            "password": ""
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


config = load_config()

MQTT_BROKER = config.get("mqtt", {}).get("broker", "localhost")
MQTT_PORT = config.get("mqtt", {}).get("port", 1883)
MQTT_USERNAME = config.get("mqtt", {}).get("username", "")
MQTT_PASSWORD = config.get("mqtt", {}).get("password", "")

# InfluxDB configuration
INFLUXDB_URL = config.get("influxdb", {}).get("url", "http://influxdb:8086")
# Ensure URL has protocol prefix
if INFLUXDB_URL and not INFLUXDB_URL.startswith(("http://", "https://")):
    INFLUXDB_URL = f"https://{INFLUXDB_URL}"
INFLUXDB_TOKEN = config.get("influxdb", {}).get("token", "my-super-secret-auth-token")
INFLUXDB_ORG = config.get("influxdb", {}).get("org", "elevator")
INFLUXDB_BUCKET = config.get("influxdb", {}).get("bucket", "elevator_data")

# Initialize InfluxDB client
influx_client = None
influx_write_api = None

if INFLUXDB_AVAILABLE:
    try:
        influx_client = InfluxDBClient(url=INFLUXDB_URL, token=INFLUXDB_TOKEN, org=INFLUXDB_ORG)
        influx_write_api = influx_client.write_api(write_options=SYNCHRONOUS)
        print(f"InfluxDB client initialized: {INFLUXDB_URL}")
    except Exception as e:
        print(f"Failed to initialize InfluxDB client: {e}")
        influx_client = None
        influx_write_api = None

# ═══════════════════════════════════════════════════════════════════════════
# Prediction Parameters
# ═══════════════════════════════════════════════════════════════════════════

# All valid building floors (1-42, skipping 13)
BUILDING_FLOORS = [f for f in range(1, 43) if f != 13]

LEARNING_DATA_DIR = Path("/data/predictor")
LEARNING_DATA_FILE = LEARNING_DATA_DIR / "learned_params.json"
DECISIONS_LOG_FILE = LEARNING_DATA_DIR / "dispatch_decisions.jsonl"
TRAINING_DATA_FILE = LEARNING_DATA_DIR / "training_data.jsonl"
DEFAULTS_FILE = Path(os.path.dirname(os.path.abspath(__file__))) / "predictor_defaults.json"

# Load static defaults from predictor_defaults.json
def _load_defaults():
    """Load static defaults from predictor_defaults.json."""
    try:
        with open(DEFAULTS_FILE, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"Could not load predictor_defaults.json: {e}, using hardcoded defaults")
        return {}

_STATIC_DEFAULTS = _load_defaults()

# Build DEFAULT_PARAMS from static defaults file
_timing = _STATIC_DEFAULTS.get("timing_defaults", {})
_scoring = _STATIC_DEFAULTS.get("scoring", {})
_stop_by_floor = _STATIC_DEFAULTS.get("stop_duration_by_floor", {})
_distance_speed = _STATIC_DEFAULTS.get("distance_speed_defaults", {})
# distance_speed_defaults is a LEGACY fallback used only when per-car timing
# data is missing (fresh deployments). The path-builder's primary timing model
# uses `accel_overhead + linear_speed` from `timing_learner.py` which the
# distance-bucket linear-per-floor approximation contradicts. Reachable via
# `get_travel_time_for_distance` → `handle_serving_refinement` only.
_ambient_calibration = _STATIC_DEFAULTS.get("ambient_calibration", {})


def _calibrated_ambient_eta(raw_eta: float) -> float:
    """Apply per-bucket calibration multiplier to an ambient ETA.

    Raw ambient ETAs are systematically optimistic — the path-builder
    can't anticipate hall calls that surface during the prediction
    horizon. Multipliers are calibrated from measured median gaps at the
    test site. See predictor_defaults.json for current values. Re-tune
    after any change to the scoring engine.
    """
    buckets = _ambient_calibration.get("buckets") or []
    if not buckets or raw_eta is None or raw_eta <= 0:
        return raw_eta
    for bucket in buckets:
        if raw_eta < bucket.get("max", float("inf")):
            return raw_eta * bucket.get("multiplier", 1.0)
    return raw_eta

DEFAULT_PARAMS = {
    # Timing parameters (from defaults file)
    "travel_time_per_floor": _timing.get("travel_time_per_floor", 1.32),
    "stop_duration_avg": _timing.get("stop_duration_avg", 16.0),
    "door_cycle_time": _timing.get("door_cycle_time", 5.0),

    # Stop phase breakdown (for more accurate ETA calculation)
    "stop_phases": {
        "deceleration_time": _timing.get("deceleration_time", 5.9),
        "aligning_time": _timing.get("aligning_time", _timing.get("aligning_time", 1.5)),
        "avg_dwell_time": _timing.get("avg_dwell_time", 8.0),
        "door_locked_time": _timing.get("door_locked_time", _timing.get("door_locked_time", 2.5)),
        "acceleration_time": _timing.get("acceleration_time", 2.0),
    },

    # Per-floor dwell times (overrides avg_dwell_time)
    "dwell_time_by_floor": {},

    # Per-floor stop durations (from defaults file)
    "stop_duration_by_floor": {int(k): v for k, v in _stop_by_floor.items()},

    # ETA model parameters
    "bypass_risk_floors": _scoring.get("bypass_risk_floors", 3),

    # Startup delay (brake release + motor engagement before car starts moving)
    "startup_delay": _timing.get("startup_delay", 1.5),

    # Distance-dependent travel time per floor (seconds/floor by distance bucket)
    # Short trips (1-5 floors): accel/decel dominated, slower per-floor
    # Medium trips (6-15 floors): mixed
    # Long trips (16+ floors): mostly cruising speed, fastest per-floor
    "distance_speed": {
        "short": _distance_speed.get("short", 1.8),
        "medium": _distance_speed.get("medium", 1.3),
        "long": _distance_speed.get("long", 1.05),
    },
}

# Will be populated by load_learned_params()
PREDICTION_PARAMS: Dict[str, Any] = {}


# ═══════════════════════════════════════════════════════════════════════════
# InfluxDB Timing Loader — Per-car timing from InfluxDB
# ═══════════════════════════════════════════════════════════════════════════

class InfluxTimingLoader:
    """
    Loads per-car timing parameters from InfluxDB.
    Replaces JSONL-based timing with live InfluxDB queries.

    Fallback chain: per-car InfluxDB → global InfluxDB avg → static defaults.
    """

    def __init__(self):
        # Per-car timing: {car_id: {metric: value}}
        self.per_car: Dict[int, Dict[str, float]] = {}
        # Global averages across all cars
        self.global_avg: Dict[str, float] = {}
        # Per-car per-floor dwell times: {car_id: {floor: dwell_time}}
        self.per_car_dwell_by_floor: Dict[int, Dict[int, float]] = {}
        # Per-car per-floor stop durations: {car_id: {floor: stop_duration}}
        self.per_car_stop_by_floor: Dict[int, Dict[int, float]] = {}
        # Per-car startup delay: {car_id: delay_seconds}
        self.per_car_startup_delay: Dict[int, float] = {}
        # Per-car distance-dependent speed: {car_id: {"short": s/floor, "medium": ..., "long": ...}}
        self.per_car_speed_by_distance: Dict[int, Dict[str, float]] = {}
        # Global distance-dependent speed averages
        self.global_speed_by_distance: Dict[str, float] = {}
        # Per-car linear travel model: {car_id: {"accel_overhead": s, "linear_speed": s/floor}}
        self.per_car_linear_model: Dict[int, Dict[str, float]] = {}
        # Global linear travel model
        self.global_linear_model: Dict[str, float] = {"accel_overhead": 2.88, "linear_speed": 0.894}
        # Per-car travel time at sample distances: {car_id: {floors: time_per_floor}}
        self.per_car_travel_samples: Dict[int, Dict[int, float]] = {}
        # Global travel time at sample distances
        self.global_travel_samples: Dict[int, float] = {}
        self.last_refresh: float = 0
        self.refresh_interval: float = 300  # 5 minutes
        self.loaded: bool = False

    def get_car_timing(self, car_id: int) -> Dict[str, float]:
        """Get timing params for a specific car, falling back to global then defaults."""
        if car_id in self.per_car:
            return self.per_car[car_id]
        if self.global_avg:
            return self.global_avg
        return {
            "travel_time_per_floor": _timing.get("travel_time_per_floor", 1.32),
            "aligning_time": _timing.get("aligning_time", 1.5),
            "door_locked_time": _timing.get("door_locked_time", 2.5),
            "avg_dwell_time": _timing.get("avg_dwell_time", 8.0),
            "deceleration_time": _timing.get("deceleration_time", 5.9),
            "acceleration_time": _timing.get("acceleration_time", 2.0),
        }

    def get_stop_duration_for_car(self, car_id: int, floor: int) -> float:
        """Get stop duration for a specific car at a specific floor."""
        # Per-car per-floor
        if car_id in self.per_car_stop_by_floor:
            car_stops = self.per_car_stop_by_floor[car_id]
            if floor in car_stops:
                return car_stops[floor]
        # Fall back to static defaults
        if floor in DEFAULT_PARAMS.get("stop_duration_by_floor", {}):
            return DEFAULT_PARAMS["stop_duration_by_floor"][floor]
        return DEFAULT_PARAMS.get("stop_duration_avg", 16.0)

    def get_dwell_time_for_car(self, car_id: int, floor: int) -> float:
        """Get dwell time for a specific car at a specific floor.

        Uses per-car dwell from InfluxDB (derived from 'stopped' state P60)
        when available, otherwise falls back to static default.
        """
        # Use per-car InfluxDB value when available
        if car_id in self.per_car:
            car_timing = self.per_car[car_id]
            if "avg_dwell_time" in car_timing:
                return car_timing["avg_dwell_time"]
        # Fall back to static default
        return _timing.get("avg_dwell_time", 12.0)

    def get_startup_delay(self, car_id: int) -> float:
        """Get startup delay for a car (brake release + motor engagement)."""
        if car_id in self.per_car_startup_delay:
            return self.per_car_startup_delay[car_id]
        return DEFAULT_PARAMS.get("startup_delay", 1.5)

    def get_linear_travel_params(self, car_id: int) -> Dict[str, float]:
        """Get linear travel model params (accel_overhead, linear_speed) for a car."""
        if car_id in self.per_car_linear_model:
            return self.per_car_linear_model[car_id]
        return self.global_linear_model

    def get_travel_time_for_distance(self, car_id: int, floors: int) -> float:
        """
        Get per-floor travel time appropriate for the given trip distance.
        Uses distance-bucketed speeds: short (1-5), medium (6-15), long (16+).
        Falls back to flat average if no bucketed data available.
        """
        bucket = self._distance_bucket(floors)

        # Try per-car distance-specific speed
        if car_id in self.per_car_speed_by_distance:
            car_speeds = self.per_car_speed_by_distance[car_id]
            if bucket in car_speeds:
                return car_speeds[bucket]

        # Try global distance-specific speed
        if bucket in self.global_speed_by_distance:
            return self.global_speed_by_distance[bucket]

        # Fall back to flat per-car average
        car_timing = self.get_car_timing(car_id)
        return car_timing.get("travel_time_per_floor",
                              DEFAULT_PARAMS.get("distance_speed", {}).get(bucket, 1.32))

    @staticmethod
    def _distance_bucket(floors: int) -> str:
        """Classify trip distance into a speed bucket."""
        if floors <= 5:
            return "short"
        elif floors <= 15:
            return "medium"
        else:
            return "long"

    def needs_refresh(self) -> bool:
        """Check if timing data needs refreshing."""
        return time.time() - self.last_refresh > self.refresh_interval

    def refresh(self):
        """Load/refresh timing data from InfluxDB."""
        if not INFLUXDB_AVAILABLE or not influx_client:
            if not self.loaded:
                print("InfluxTimingLoader: InfluxDB not available, using defaults")
                self.loaded = True
            return

        try:
            query_api = influx_client.query_api()
            bucket = INFLUXDB_BUCKET

            # Query 1: Travel time per floor (from trip measurements)
            self._load_travel_times(query_api, bucket)

            # Query 2: Aligning time (state_duration where state=aligning)
            self._load_state_durations(query_api, bucket, "aligning", "aligning_time")

            # Query 3: Door locked time (state_duration where state=door_locked)
            self._load_state_durations(query_api, bucket, "door_locked", "door_locked_time")

            # Query 4: Dwell time (from stopped state duration, which captures
            # the full time from car stopping to departing)
            self._load_avg_dwell(query_api, bucket)

            # Query 5: Deceleration time (slowing + leveling combined)
            # Full deceleration sequence: moving → slowing (~5.5s) → leveling (~0.4s) → stopped
            self._load_deceleration_time(query_api, bucket)

            # Query 6: Per-floor dwell times
            self._load_per_floor_dwell(query_api, bucket)

            # Query 7: Startup delay (brake release + motor engagement)
            self._load_startup_delay(query_api, bucket)

            # Query 8: Distance-dependent travel speed (bucketed by trip distance)
            self._load_distance_speed(query_api, bucket)

            # Query 9: Linear travel model (accel_overhead + linear_speed × floors)
            self._load_linear_travel_model(query_api, bucket)

            # Compute global averages across all cars
            self._compute_global_averages()

            self.last_refresh = time.time()
            self.loaded = True

            car_summary = ", ".join(
                f"Car{cid}: {t.get('travel_time_per_floor', '?'):.2f}s/floor"
                + (f" startup={self.per_car_startup_delay.get(cid, '?')}s" if cid in self.per_car_startup_delay else "")
                for cid, t in sorted(self.per_car.items())
            )
            linear_summary = ""
            if self.global_linear_model:
                lm = self.global_linear_model
                linear_summary = f" [linear: {lm.get('accel_overhead', '?')}s + {lm.get('linear_speed', '?')}s/fl]"
            samples_summary = ""
            if self.global_travel_samples:
                samples = self.global_travel_samples
                samples_summary = " [s/fl@1,10,20,30,40: " + ",".join(
                    f"{samples.get(f, '-')}" for f in [1, 10, 20, 30, 40]
                ) + "]"
            print(f"InfluxTimingLoader: Refreshed per-car timing [{car_summary}]{linear_summary}{samples_summary}")

        except Exception as e:
            print(f"InfluxTimingLoader: Error refreshing from InfluxDB: {e}")
            if not self.loaded:
                print("  Using static defaults as fallback")
                self.loaded = True

    def _load_travel_times(self, query_api, bucket: str):
        """Load travel time per floor from trip measurements."""
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -24h)
            |> filter(fn: (r) => r._measurement == "trip")
            |> filter(fn: (r) => r._field == "avg_speed")
            |> group(columns: ["car_id"])
            |> mean()
        '''
        try:
            tables = query_api.query(query)
            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    avg_speed = record.get_value()
                    if car_id > 0 and avg_speed and avg_speed > 0:
                        # avg_speed is floors/minute, convert to seconds/floor
                        travel_time = 60.0 / avg_speed
                        if car_id not in self.per_car:
                            self.per_car[car_id] = {}
                        self.per_car[car_id]["travel_time_per_floor"] = round(travel_time, 3)
        except Exception as e:
            print(f"  InfluxTimingLoader: travel_times query failed: {e}")

    def _load_state_durations(self, query_api, bucket: str, state_name: str, metric_key: str):
        """Load a timing metric from state_duration measurements.
        Uses two-pass approach: compute mean, then re-query excluding values > 3x mean."""
        # Pass 1: raw mean per car
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -24h)
            |> filter(fn: (r) => r._measurement == "state_duration")
            |> filter(fn: (r) => r.state == "{state_name}")
            |> filter(fn: (r) => r._field == "duration")
            |> filter(fn: (r) => r._value > 0.0)
            |> group(columns: ["car_id"])
            |> mean()
        '''
        try:
            raw_means = {}  # {car_id: mean}
            tables = query_api.query(query)
            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    duration = record.get_value()
                    if car_id > 0 and duration is not None and duration > 0:
                        raw_means[car_id] = duration

            # Pass 2: re-query with 3x mean cap per car
            for car_id, raw_mean in raw_means.items():
                cap = raw_mean * 3.0
                filtered_query = f'''
                from(bucket: "{bucket}")
                    |> range(start: -24h)
                    |> filter(fn: (r) => r._measurement == "state_duration")
                    |> filter(fn: (r) => r.state == "{state_name}")
                    |> filter(fn: (r) => r._field == "duration")
                    |> filter(fn: (r) => r._value > 0.0 and r._value <= {cap})
                    |> filter(fn: (r) => r.car_id == "{car_id}")
                    |> mean()
                '''
                filtered_tables = query_api.query(filtered_query)
                for table in filtered_tables:
                    for record in table.records:
                        duration = record.get_value()
                        if duration is not None and duration > 0:
                            if car_id not in self.per_car:
                                self.per_car[car_id] = {}
                            self.per_car[car_id][metric_key] = round(duration, 2)
        except Exception as e:
            print(f"  InfluxTimingLoader: {state_name} query failed: {e}")

    def _load_deceleration_time(self, query_api, bucket: str):
        """Load deceleration time as slowing + leveling combined per car."""
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -24h)
            |> filter(fn: (r) => r._measurement == "state_duration")
            |> filter(fn: (r) => r.state == "slowing" or r.state == "leveling")
            |> filter(fn: (r) => r._field == "duration")
            |> group(columns: ["car_id", "state"])
            |> mean()
        '''
        try:
            # Collect mean duration per car per state
            car_states = {}  # {car_id: {"slowing": val, "leveling": val}}
            tables = query_api.query(query)
            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    state_name = record.values.get("state", "")
                    duration = record.get_value()
                    if car_id > 0 and duration is not None and duration > 0:
                        if car_id not in car_states:
                            car_states[car_id] = {}
                        car_states[car_id][state_name] = duration

            # Sum slowing + leveling for each car
            for car_id, durations in car_states.items():
                total = sum(durations.values())
                if total > 0:
                    if car_id not in self.per_car:
                        self.per_car[car_id] = {}
                    self.per_car[car_id]["deceleration_time"] = round(total, 2)
        except Exception as e:
            print(f"  InfluxTimingLoader: deceleration query failed: {e}")

    def _load_per_floor_dwell(self, query_api, bucket: str):
        """Load per-floor dwell times per car."""
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -24h)
            |> filter(fn: (r) => r._measurement == "state_duration")
            |> filter(fn: (r) => r.state == "door_open")
            |> filter(fn: (r) => r._field == "duration")
            |> group(columns: ["car_id", "floor"])
            |> mean()
        '''
        try:
            tables = query_api.query(query)
            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    floor_str = record.values.get("floor", "0")
                    try:
                        floor = int(floor_str)
                    except (ValueError, TypeError):
                        continue
                    duration = record.get_value()
                    if car_id > 0 and floor > 0 and duration is not None and duration > 0:
                        if car_id not in self.per_car_dwell_by_floor:
                            self.per_car_dwell_by_floor[car_id] = {}
                        self.per_car_dwell_by_floor[car_id][floor] = round(duration, 2)
        except Exception as e:
            print(f"  InfluxTimingLoader: per_floor_dwell query failed: {e}")

    def _load_avg_dwell(self, query_api, bucket: str):
        """Load average dwell time per car from the 'stopped' state duration.

        The 'stopped' state measures the full time from motion='stopped' to
        motion changing (door opens, passengers board/exit, door closes).
        We use the median of stops between 3-60s (filtering out brief
        transitions and long idle periods) and subtract door_close_time
        since the predictor adds that separately.
        """
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -24h)
            |> filter(fn: (r) => r._measurement == "state_duration")
            |> filter(fn: (r) => r.state == "stopped")
            |> filter(fn: (r) => r._field == "duration")
            |> filter(fn: (r) => r._value >= 3.0 and r._value <= 60.0)
            |> group(columns: ["car_id"])
            |> quantile(q: 0.6)
        '''
        try:
            tables = query_api.query(query)
            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    stopped_duration = record.get_value()
                    if car_id > 0 and stopped_duration is not None and stopped_duration > 0:
                        if car_id not in self.per_car:
                            self.per_car[car_id] = {}
                        # Subtract door_close_time since predictor adds it separately
                        door_close = self.per_car.get(car_id, {}).get(
                            "door_locked_time", _timing.get("door_locked_time", 2.5))
                        avg_dwell = max(3.0, stopped_duration - door_close)
                        self.per_car[car_id]["avg_dwell_time"] = round(avg_dwell, 2)
        except Exception as e:
            print(f"  InfluxTimingLoader: avg_dwell (stopped state) query failed: {e}")

    def _load_startup_delay(self, query_api, bucket: str):
        """Load startup delay per car from startup_delay measurements."""
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -24h)
            |> filter(fn: (r) => r._measurement == "startup_delay")
            |> filter(fn: (r) => r._field == "delay")
            |> filter(fn: (r) => r._value > 0.0)
            |> group(columns: ["car_id"])
            |> mean()
        '''
        try:
            tables = query_api.query(query)
            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    delay = record.get_value()
                    if car_id > 0 and delay is not None and delay > 0:
                        self.per_car_startup_delay[car_id] = round(delay, 2)
        except Exception as e:
            print(f"  InfluxTimingLoader: startup_delay query failed: {e}")

    def _load_distance_speed(self, query_api, bucket: str):
        """
        Load distance-dependent travel speed from trip measurements.
        Queries all trips, buckets by floors_traveled, and computes avg speed per bucket per car.
        Buckets: short (1-5 floors), medium (6-15 floors), long (16+ floors).
        """
        # Query raw trip data with both avg_speed and floors_traveled
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -24h)
            |> filter(fn: (r) => r._measurement == "trip")
            |> filter(fn: (r) => r._field == "avg_speed" or r._field == "floors_traveled")
            |> pivot(rowKey: ["_time", "car_id"], columnKey: ["_field"], valueColumn: "_value")
            |> filter(fn: (r) => r.avg_speed > 0 and r.floors_traveled > 0)
        '''
        try:
            tables = query_api.query(query)
            # Collect data per car per bucket: {car_id: {bucket: [travel_time_per_floor values]}}
            car_bucket_speeds: Dict[int, Dict[str, list]] = {}

            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    avg_speed = record.values.get("avg_speed")
                    floors_traveled = record.values.get("floors_traveled")

                    if car_id <= 0 or not avg_speed or avg_speed <= 0 or not floors_traveled:
                        continue

                    travel_time = 60.0 / avg_speed  # floors/min -> seconds/floor
                    bucket_name = self._distance_bucket(int(floors_traveled))

                    if car_id not in car_bucket_speeds:
                        car_bucket_speeds[car_id] = {}
                    if bucket_name not in car_bucket_speeds[car_id]:
                        car_bucket_speeds[car_id][bucket_name] = []
                    car_bucket_speeds[car_id][bucket_name].append(travel_time)

            # Compute means per car per bucket
            for car_id, buckets in car_bucket_speeds.items():
                self.per_car_speed_by_distance[car_id] = {}
                for bucket_name, speeds in buckets.items():
                    if speeds:
                        mean_speed = sum(speeds) / len(speeds)
                        self.per_car_speed_by_distance[car_id][bucket_name] = round(mean_speed, 3)

            # Compute global averages per bucket
            all_bucket_speeds: Dict[str, list] = {}
            for car_speeds in car_bucket_speeds.values():
                for bucket_name, speeds in car_speeds.items():
                    if bucket_name not in all_bucket_speeds:
                        all_bucket_speeds[bucket_name] = []
                    all_bucket_speeds[bucket_name].extend(speeds)

            for bucket_name, speeds in all_bucket_speeds.items():
                if speeds:
                    self.global_speed_by_distance[bucket_name] = round(sum(speeds) / len(speeds), 3)

        except Exception as e:
            print(f"  InfluxTimingLoader: distance_speed query failed: {e}")

    def _load_linear_travel_model(self, query_api, bucket: str):
        """
        Load linear travel model from trip measurements.
        Model: moving_time = accel_overhead + linear_speed × floors
        Also computes travel time at sample distances (1, 10, 20, 30, 40 floors).
        """
        # Query trip data with duration and floors
        query = f'''
        from(bucket: "{bucket}")
            |> range(start: -7d)
            |> filter(fn: (r) => r._measurement == "trip")
            |> filter(fn: (r) => r._field == "trip_duration" or r._field == "floors_traveled")
            |> pivot(rowKey: ["_time", "car_id"], columnKey: ["_field"], valueColumn: "_value")
            |> filter(fn: (r) => r.trip_duration > 0 and r.floors_traveled >= 1 and r.trip_duration < 60)
        '''
        try:
            tables = query_api.query(query)
            # Collect data per car: {car_id: [(floors, duration), ...]}
            car_trips: Dict[int, list] = {}
            all_trips = []

            for table in tables:
                for record in table.records:
                    car_id = int(record.values.get("car_id", 0))
                    floors = record.values.get("floors_traveled")
                    duration = record.values.get("trip_duration")

                    if car_id <= 0 or not floors or not duration:
                        continue

                    floors = int(floors)
                    if car_id not in car_trips:
                        car_trips[car_id] = []
                    car_trips[car_id].append((floors, duration))
                    all_trips.append((floors, duration))

            # Fit linear model per car: duration = accel_overhead + linear_speed × floors
            for car_id, trips in car_trips.items():
                if len(trips) < 20:  # Need enough data points
                    continue

                # Weighted least squares fit
                n = len(trips)
                sum_x = sum(f for f, d in trips)
                sum_y = sum(d for f, d in trips)
                sum_xy = sum(f * d for f, d in trips)
                sum_xx = sum(f * f for f, d in trips)

                denom = n * sum_xx - sum_x * sum_x
                if denom == 0:
                    continue

                linear_speed = (n * sum_xy - sum_x * sum_y) / denom
                accel_overhead = (sum_y - linear_speed * sum_x) / n

                # Sanity check: speed should be positive and reasonable
                if 0.5 < linear_speed < 2.0 and 0 < accel_overhead < 10:
                    self.per_car_linear_model[car_id] = {
                        "accel_overhead": round(accel_overhead, 2),
                        "linear_speed": round(linear_speed, 3),
                    }

                # Compute sample travel times at specific distances
                self.per_car_travel_samples[car_id] = {}
                for sample_floors in [1, 10, 20, 30, 40]:
                    # Average actual duration for trips near this distance
                    nearby = [d / f for f, d in trips if abs(f - sample_floors) <= 2 and f > 0]
                    if nearby:
                        self.per_car_travel_samples[car_id][sample_floors] = round(sum(nearby) / len(nearby), 2)

            # Fit global linear model
            if len(all_trips) >= 50:
                n = len(all_trips)
                sum_x = sum(f for f, d in all_trips)
                sum_y = sum(d for f, d in all_trips)
                sum_xy = sum(f * d for f, d in all_trips)
                sum_xx = sum(f * f for f, d in all_trips)

                denom = n * sum_xx - sum_x * sum_x
                if denom != 0:
                    linear_speed = (n * sum_xy - sum_x * sum_y) / denom
                    accel_overhead = (sum_y - linear_speed * sum_x) / n

                    if 0.5 < linear_speed < 2.0 and 0 < accel_overhead < 10:
                        self.global_linear_model = {
                            "accel_overhead": round(accel_overhead, 2),
                            "linear_speed": round(linear_speed, 3),
                        }

                # Global sample travel times
                for sample_floors in [1, 10, 20, 30, 40]:
                    nearby = [d / f for f, d in all_trips if abs(f - sample_floors) <= 2 and f > 0]
                    if nearby:
                        self.global_travel_samples[sample_floors] = round(sum(nearby) / len(nearby), 2)

        except Exception as e:
            print(f"  InfluxTimingLoader: linear_travel_model query failed: {e}")

    def _compute_global_averages(self):
        """Compute global averages across all cars."""
        if not self.per_car:
            return
        metrics = ["travel_time_per_floor", "aligning_time", "door_locked_time",
                    "avg_dwell_time", "deceleration_time", "acceleration_time"]
        for metric in metrics:
            values = [car[metric] for car in self.per_car.values() if metric in car]
            if values:
                self.global_avg[metric] = round(sum(values) / len(values), 3)

    def get_all_car_timing(self) -> Dict:
        """Get all per-car timing data for API/UI display."""
        return {
            "per_car": {str(cid): timing for cid, timing in self.per_car.items()},
            "global_avg": self.global_avg,
            "defaults": {
                "travel_time_per_floor": _timing.get("travel_time_per_floor", 1.32),
                "aligning_time": _timing.get("aligning_time", 1.5),
                "door_locked_time": _timing.get("door_locked_time", 2.5),
                "avg_dwell_time": _timing.get("avg_dwell_time", 8.0),
                "deceleration_time": _timing.get("deceleration_time", 5.9),
                "acceleration_time": _timing.get("acceleration_time", 2.0),
                "startup_delay": _timing.get("startup_delay", 1.5),
            },
            "startup_delay": {str(cid): d for cid, d in self.per_car_startup_delay.items()},
            "speed_by_distance": {
                "per_car": {str(cid): speeds for cid, speeds in self.per_car_speed_by_distance.items()},
                "global": self.global_speed_by_distance,
                "defaults": DEFAULT_PARAMS.get("distance_speed", {}),
            },
            "linear_model": {
                "per_car": {str(cid): model for cid, model in self.per_car_linear_model.items()},
                "global": self.global_linear_model,
                "defaults": {"accel_overhead": 2.88, "linear_speed": 0.894},
            },
            "travel_samples": {
                "per_car": {str(cid): samples for cid, samples in self.per_car_travel_samples.items()},
                "global": self.global_travel_samples,
            },
            "loaded": self.loaded,
            "last_refresh": self.last_refresh,
        }


# Global instance
timing_loader = InfluxTimingLoader()


# ═══════════════════════════════════════════════════════════════════════════
# Data Classes
# ═══════════════════════════════════════════════════════════════════════════

@dataclass
class ElevatorState:
    """Current state of a single elevator."""
    car_id: int
    floor: Optional[int] = None
    motion: str = "unknown"
    direction: Optional[str] = None
    door: str = "unknown"
    service_direction: Optional[str] = None
    is_parking: bool = False
    independent_service: bool = False
    selections: List[int] = field(default_factory=list)
    last_update: float = 0.0
    door_opened_at: Optional[float] = None  # timestamp when door opened (for ETA adjustment)
    door_closed_at: Optional[float] = None  # timestamp when door closed (for brief closure detection)
    door_opening_at: Optional[float] = None  # timestamp when door started opening (for retry detection)
    journey_start_floor: Optional[int] = None  # floor where current journey began (for speed calculation)
    # Stop reason: why the car stopped at current floor (persists until car moves)
    # Format: {"type": "hall_call"|"selection", "direction": "up"|"down"|None, "floor": int}
    stop_reason: Optional[dict] = None
    # Speed tracking: measure actual travel speed from floor changes
    last_floor_time: Optional[float] = None  # timestamp of last floor change
    current_speed: Optional[float] = None  # seconds per floor (lower = faster)
    peak_speed: Optional[float] = None  # fastest speed during journey (lowest s/floor, before slowing)
    marker_speed: Optional[float] = None  # seconds per encoder marker transition (from bytes[14:15])
    display_speed: Optional[float] = None  # synthetic speed in floors/sec from sniffer
    waiting_since: Optional[float] = None  # timestamp when car started waiting (stopped, door closed, no selections)


@dataclass
class HallCall:
    """A pending hall call."""
    floor: int
    direction: str  # "up" or "down"
    timestamp: float
    predicted_car: Optional[int] = None
    predicted_eta: Optional[float] = None  # seconds


@dataclass
class Prediction:
    """Dispatch prediction for a hall call."""
    floor: int
    direction: str
    predicted_car: int
    eta_seconds: float
    confidence: float  # 0.0 to 1.0
    timestamp: float
    reason: str = ""
    window: int = 0  # Prediction window in seconds (0, 2, 4, 6, 8, 10)


@dataclass
class WindowPrediction:
    """Prediction made at a specific time window after hall call."""
    window_seconds: int  # 0, 2, 4, 6, 8, 10
    predicted_car: Optional[int]  # ETA-first prediction (None if no valid candidates)
    predicted_eta: Optional[float]  # ETA estimate (None if no valid candidates)
    confidence: float
    timestamp: float
    reason: str = ""
    # State snapshot at this window
    car_states: Dict[int, dict] = field(default_factory=dict)
    scoring_breakdown: Dict[int, dict] = field(default_factory=dict)
    # State deltas since previous window (what changed)
    state_deltas: Dict[int, dict] = field(default_factory=dict)
    # ETA-first prediction
    eta_first_predicted_car: Optional[int] = None
    eta_first_predicted_eta: Optional[float] = None
    # ETA breakdown for predicted car (travel, stops, door, reversal)
    eta_breakdown: Optional[dict] = None
    # Hall calls at this window (for debugging visibility issues)
    hall_calls_up: Optional[List[int]] = None
    hall_calls_down: Optional[List[int]] = None


@dataclass
class AnticipatedPassenger:
    """
    Passenger anticipated from a hall call.

    Created when a hall call appears and assigned to a car.
    Tracks where we think the passenger will go until they press a floor button.
    """
    pickup_floor: int           # Where they board (hall call floor)
    direction: str              # "up" or "down"
    anticipated_dest: int       # Where we think they're going (DOWN→F1, UP→+12)
    created_at: float           # Timestamp when anticipation was created
    hall_call_cleared: bool = False  # True when hall call clears (passenger boarding)
    actual_dest: Optional[int] = None  # Set when selection appears, replaces anticipated
    matched_at: Optional[float] = None  # Timestamp when matched to a selection


class CarPassengerTracker:
    """
    Per-car tracking of anticipated passengers.

    Manages the lifecycle:
    1. Hall call appears → add anticipated passenger
    2. Hall call clears → mark as boarding (waiting for selection)
    3. Selection appears → match to anticipated passenger, set actual destination
    4. Car completes trip → clear passengers
    """

    def __init__(self, car_id: int):
        self.car_id = car_id
        self.passengers: List[AnticipatedPassenger] = []

    def add_from_hall_call(self, floor: int, direction: str) -> AnticipatedPassenger:
        """Add anticipated passenger when hall call is assigned to this car."""
        # Calculate anticipated destination
        if direction == "down":
            dest = 1  # DOWN passengers go to lobby
        else:
            dest = min(floor + 12, 42)  # UP passengers go ~12 floors up (max F42)

        passenger = AnticipatedPassenger(
            pickup_floor=floor,
            direction=direction,
            anticipated_dest=dest,
            created_at=time.time(),
        )
        self.passengers.append(passenger)
        return passenger

    def mark_hall_call_cleared(self, floor: int, direction: str) -> bool:
        """
        Mark that a hall call was served - passenger is boarding.
        Returns True if a matching passenger was found.
        """
        for p in self.passengers:
            if p.pickup_floor == floor and p.direction == direction and not p.hall_call_cleared:
                p.hall_call_cleared = True
                return True
        return False

    def match_selection(self, selection: int, current_floor: int) -> Optional[AnticipatedPassenger]:
        """
        Try to match a new selection to an anticipated passenger.
        Returns the matched passenger if found.

        Matching rules:
        - Passenger must be boarding (hall_call_cleared=True) or at pickup floor
        - Passenger must not already have actual_dest
        - Selection must be in correct direction from pickup floor
        """
        for p in self.passengers:
            # Skip if already matched
            if p.actual_dest is not None:
                continue

            # Check if this selection makes sense for this passenger
            if p.direction == "down" and selection < p.pickup_floor:
                # DOWN passenger going below pickup - valid
                p.actual_dest = selection
                p.matched_at = time.time()
                return p
            elif p.direction == "up" and selection > p.pickup_floor:
                # UP passenger going above pickup - valid
                p.actual_dest = selection
                p.matched_at = time.time()
                return p

        return None

    def remove_passenger(self, pickup_floor: int, direction: str) -> bool:
        """Remove a passenger (e.g., when they've exited)."""
        for i, p in enumerate(self.passengers):
            if p.pickup_floor == pickup_floor and p.direction == direction:
                self.passengers.pop(i)
                return True
        return False

    def clear_completed_passengers(self, current_floor: int, current_direction: str):
        """
        Remove passengers who have reached their destination.
        Called when car stops at a floor.
        """
        to_remove = []
        for p in self.passengers:
            dest = p.actual_dest if p.actual_dest is not None else p.anticipated_dest
            if dest == current_floor:
                to_remove.append(p)

        for p in to_remove:
            self.passengers.remove(p)

    def get_furthest_dest(self, direction: str) -> Optional[int]:
        """
        Get the furthest destination for passengers going this direction.
        Uses actual_dest if known, otherwise anticipated_dest.
        Returns None if no passengers going this direction.
        """
        dests = []
        for p in self.passengers:
            if p.direction == direction:
                dest = p.actual_dest if p.actual_dest is not None else p.anticipated_dest
                dests.append(dest)

        if not dests:
            return None

        if direction == "down":
            return min(dests)  # Furthest down = lowest floor
        else:
            return max(dests)  # Furthest up = highest floor

    def get_passengers_by_direction(self, direction: str) -> List[AnticipatedPassenger]:
        """Get all passengers going in a direction."""
        return [p for p in self.passengers if p.direction == direction]

    def clear_all(self):
        """Clear all passengers (e.g., on car reset)."""
        self.passengers = []

    def __repr__(self):
        return f"CarPassengerTracker(car={self.car_id}, passengers={len(self.passengers)})"


def assign_passenger_to_car(car_id: int, floor: int, direction: str) -> Optional[AnticipatedPassenger]:
    """
    Add anticipated passenger when a prediction assigns a car to a hall call.

    This should be called when:
    - A new prediction is created (predict_dispatch stores in active_predictions)
    - A prediction is reassigned to a different car

    Returns the created passenger, or None if tracker not found.
    """
    tracker = state.get_passenger_tracker(car_id)
    if not tracker:
        return None

    # Check if passenger already exists for this hall call
    for p in tracker.passengers:
        if p.pickup_floor == floor and p.direction == direction:
            # Already tracking this passenger
            return p

    passenger = tracker.add_from_hall_call(floor, direction)
    print(f"[PASSENGER] Added anticipated passenger for F{floor} {direction} on Car{car_id} "
          f"(dest: F{passenger.anticipated_dest})")
    return passenger


def reassign_passenger(old_car_id: int, new_car_id: int, floor: int, direction: str) -> bool:
    """
    Move passenger anticipation from old car to new car during reassignment.

    Returns True if passenger was moved successfully.
    """
    old_tracker = state.get_passenger_tracker(old_car_id)
    new_tracker = state.get_passenger_tracker(new_car_id)

    if not old_tracker or not new_tracker:
        return False

    # Remove from old car
    old_tracker.remove_passenger(floor, direction)

    # Add to new car (unless already there)
    for p in new_tracker.passengers:
        if p.pickup_floor == floor and p.direction == direction:
            return True  # Already on new car

    passenger = new_tracker.add_from_hall_call(floor, direction)
    print(f"[PASSENGER] Reassigned F{floor} {direction} from Car{old_car_id} to Car{new_car_id}")
    return True


def mark_passenger_boarding(car_id: int, floor: int, direction: str) -> bool:
    """
    Mark that a hall call was served and passenger is boarding.

    This should be called when the halls/served MQTT message is received.
    Returns True if a matching passenger was found and marked.
    """
    tracker = state.get_passenger_tracker(car_id)
    if not tracker:
        return False

    result = tracker.mark_hall_call_cleared(floor, direction)
    if result:
        print(f"[PASSENGER] Car{car_id} boarding passenger from F{floor} {direction}")
    return result


def compute_state_deltas(prev_states: Dict[int, dict], curr_states: Dict[int, dict]) -> Dict[int, dict]:
    """Compute what changed between two state snapshots."""
    deltas = {}
    for car_id, curr in curr_states.items():
        prev = prev_states.get(car_id, {})
        car_delta = {}

        # Track floor changes
        if curr.get("floor") != prev.get("floor"):
            car_delta["floor_changed"] = True
            car_delta["floor_from"] = prev.get("floor")
            car_delta["floor_to"] = curr.get("floor")
            if prev.get("floor") and curr.get("floor"):
                car_delta["floors_moved"] = curr["floor"] - prev["floor"]

        # Track motion changes
        if curr.get("motion") != prev.get("motion"):
            car_delta["motion_changed"] = True
            car_delta["motion_from"] = prev.get("motion")
            car_delta["motion_to"] = curr.get("motion")
            # Detect key transitions
            if prev.get("motion") == "stopped" and curr.get("motion") in ("moving", "brake_release"):
                car_delta["started_moving"] = True
            if prev.get("motion") in ("moving", "slowing") and curr.get("motion") == "stopped":
                car_delta["stopped"] = True

        # Track direction changes
        if curr.get("direction") != prev.get("direction"):
            car_delta["direction_changed"] = True
            car_delta["direction_from"] = prev.get("direction")
            car_delta["direction_to"] = curr.get("direction")

        # Track service_direction changes (KEY SIGNAL!)
        if curr.get("service_direction") != prev.get("service_direction"):
            car_delta["service_direction_changed"] = True
            car_delta["service_direction_from"] = prev.get("service_direction")
            car_delta["service_direction_to"] = curr.get("service_direction")
            # Detect commitment to serve
            if prev.get("service_direction") in (None, "none") and curr.get("service_direction") in ("up", "down"):
                car_delta["committed_to_serve"] = curr.get("service_direction")

        # Track selection changes
        prev_sels = set(prev.get("selections", []))
        curr_sels = set(curr.get("selections", []))
        if prev_sels != curr_sels:
            car_delta["selections_changed"] = True
            car_delta["selections_added"] = list(curr_sels - prev_sels)
            car_delta["selections_removed"] = list(prev_sels - curr_sels)

        # Track parking status
        if curr.get("is_parking") != prev.get("is_parking"):
            car_delta["parking_changed"] = True
            car_delta["is_parking"] = curr.get("is_parking")

        if car_delta:
            deltas[car_id] = car_delta

    return deltas


# Time windows for accuracy tracking/validation (in seconds)
PREDICTION_WINDOWS = [0, 2, 4, 6, 8, 10]
# Snapshot interval for continuous tracking until served
SNAPSHOT_INTERVAL = 2
# No max tracking time - predictions run until hall call is served (cleared)


@dataclass
class PendingPrediction:
    """A prediction awaiting outcome with multi-window tracking."""
    floor: int
    direction: str
    bank: int
    timestamp: float  # When hall call was first detected
    # Predictions at each time window: window_seconds -> WindowPrediction
    window_predictions: Dict[int, WindowPrediction] = field(default_factory=dict)
    # Latest state (for backwards compat)
    car_states: Dict[int, dict] = field(default_factory=dict)
    scoring_breakdown: Dict[int, dict] = field(default_factory=dict)

    # Track prediction methods - initial (0s) and final
    # Initial predictions (set once at 0s window)
    eta_first_initial: Optional[int] = None
    ml_initial: Optional[int] = None
    # Final predictions (updated on each window)
    eta_first_final: Optional[int] = None
    ml_final: Optional[int] = None
    published_method: str = "eta_first"
    # Track predictions by method at each window: {window_seconds: predicted_car}
    eta_first_by_window: Dict[int, int] = field(default_factory=dict)
    ml_by_window: Dict[int, int] = field(default_factory=dict)
    ml_confidence_by_window: Dict[int, float] = field(default_factory=dict)

    # Bypass exclusion: cars that were bypass-excluded at window 0, held across later windows
    bypass_excluded_cars: set = field(default_factory=set)

    # Dispatch response memory: cars that transitioned stopped→moving shortly after hall call
    # Maps car_id → {window, prev_floor, reason}
    dispatch_responders: Dict[int, dict] = field(default_factory=dict)

    # Override tracking: triggered when car is slowing at floor with matching service_direction
    override_triggered: bool = False
    override_car: Optional[int] = None
    override_window: Optional[int] = None  # Window when override triggered
    pre_override_car: Optional[int] = None  # What we predicted before override

    # ETA tracking for validation
    initial_eta: Optional[float] = None  # ETA at 0s window
    eta_at_2s: Optional[float] = None    # ETA at 2s window (more stable than 0s)
    latest_eta: Optional[float] = None   # Most recent ETA calculation
    eta_history: List[Tuple[float, float]] = field(default_factory=list)  # [(timestamp, eta), ...]

    # Alerts that occurred during this prediction's tracking period
    alerts: List[dict] = field(default_factory=list)  # [{"car_id": int, "type": str, "floor": int, "message": str, "timestamp": float}, ...]

    # For backwards compatibility, expose the latest prediction
    @property
    def predicted_car(self) -> Optional[int]:
        if not self.window_predictions:
            return None
        latest = max(self.window_predictions.keys())
        return self.window_predictions[latest].predicted_car

    @property
    def predicted_eta(self) -> Optional[float]:
        if not self.window_predictions:
            return None
        latest = max(self.window_predictions.keys())
        return self.window_predictions[latest].predicted_eta

    @property
    def confidence(self) -> float:
        if not self.window_predictions:
            return 0.0
        latest = max(self.window_predictions.keys())
        return self.window_predictions[latest].confidence

    @property
    def reason(self) -> str:
        if not self.window_predictions:
            return ""
        latest = max(self.window_predictions.keys())
        return self.window_predictions[latest].reason


# ═══════════════════════════════════════════════════════════════════════════
# Learning Engine
# ═══════════════════════════════════════════════════════════════════════════

class PredictionTracker:
    """Tracks pending predictions over their window cascade and records
    outcomes when calls are served. Despite the legacy name and on-disk
    file (`learned_params.json`), this class **does not adapt parameters
    from outcomes** — it only records accuracy statistics. Timing/scoring
    parameters live in `predictor_defaults.json` and are static unless
    edited by hand. See plan: C1 in audit.
    """

    def __init__(self):
        # Global defaults (used as base for all banks)
        self.default_params = copy.deepcopy(DEFAULT_PARAMS)
        # Per-bank parameters: bank_id -> params dict
        self.bank_params: Dict[int, Dict[str, Any]] = {}
        # For backwards compatibility, keep a global params reference (uses bank 1)
        self.params = self.default_params
        self.pending: Dict[Tuple[int, int, str], PendingPrediction] = {}  # (bank, floor, dir) -> prediction
        # Per-bank stats
        self.bank_stats: Dict[int, Dict] = {}
        # Global stats (aggregated)
        self.stats = {
            "total_predictions": 0,
            "correct_predictions": 0,
            "factor_accuracy": defaultdict(lambda: {"correct": 0, "total": 0}),
        }
        self.load_params()

    def get_params(self, bank: int) -> Dict[str, Any]:
        """Get parameters for a specific bank (creates with defaults if needed)."""
        if bank not in self.bank_params:
            self.bank_params[bank] = copy.deepcopy(self.default_params)
        return self.bank_params[bank]

    # EMA weight for dwell-time learning. 0.1 means each new observation
    # contributes 10% to the running average; settles within ~25 samples.
    DWELL_EMA_ALPHA = 0.1
    # Filter implausible dwell samples (brief reopens, stuck-door incidents).
    DWELL_MIN_SECONDS = 3.0
    DWELL_MAX_SECONDS = 60.0

    def record_dwell(self, bank: int, floor: int, dwell_seconds: float, car_id: int = None):
        """Update the EMA of per-floor dwell time from one measured outcome.

        Called when a car's door transitions open → closing/closed. The
        observed dwell is the door-open duration (boarding + door cycle).
        Outliers are dropped: <3 s = brief reopen / blocked door, >60 s =
        held-door alert. Persisted via `save_params()` which is called
        every 10 outcomes from `record_outcome`.
        """
        if dwell_seconds < self.DWELL_MIN_SECONDS or dwell_seconds > self.DWELL_MAX_SECONDS:
            return
        params = self.get_params(bank)
        dwell_map = params.setdefault("dwell_time_by_floor", {})
        # Reader uses `str(floor)` as key (see calculate_stop_duration), so
        # write the same way to keep the lookup honest.
        floor_key = str(floor)
        prev = dwell_map.get(floor_key)
        if prev is None:
            dwell_map[floor_key] = round(dwell_seconds, 2)
        else:
            new_avg = self.DWELL_EMA_ALPHA * dwell_seconds + (1.0 - self.DWELL_EMA_ALPHA) * prev
            dwell_map[floor_key] = round(new_avg, 2)

    def get_stats(self, bank: int) -> Dict:
        """Get stats for a specific bank (creates if needed)."""
        if bank not in self.bank_stats:
            self.bank_stats[bank] = {
                "total_predictions": 0,
                "correct_predictions": 0,
                "factor_accuracy": defaultdict(lambda: {"correct": 0, "total": 0}),
                # Per-window accuracy tracking
                "window_accuracy": {w: {"total": 0, "correct": 0} for w in PREDICTION_WINDOWS},
                # Per-method accuracy tracking
                "method_accuracy": {
                    "eta_first": {"total": 0, "correct": 0},
                },
            }
        # Ensure window_accuracy exists for older stats
        if "window_accuracy" not in self.bank_stats[bank]:
            self.bank_stats[bank]["window_accuracy"] = {w: {"total": 0, "correct": 0} for w in PREDICTION_WINDOWS}
        # Ensure method_accuracy exists for older stats
        if "method_accuracy" not in self.bank_stats[bank]:
            self.bank_stats[bank]["method_accuracy"] = {
                "eta_first": {"total": 0, "correct": 0},
            }
        return self.bank_stats[bank]

    def load_params(self):
        """Load learned parameters from file (per-bank)."""
        try:
            if LEARNING_DATA_FILE.exists():
                with open(LEARNING_DATA_FILE, 'r') as f:
                    saved = json.load(f)

                    # Load per-bank params
                    for bank_str, bank_data in saved.get("banks", {}).items():
                        bank = int(bank_str)
                        self.bank_params[bank] = copy.deepcopy(self.default_params)
                        for key, value in bank_data.get("params", {}).items():
                            if key == "stop_duration_by_floor":
                                self.bank_params[bank][key] = {int(k): v for k, v in value.items()}
                            else:
                                self.bank_params[bank][key] = value
                        # Load per-bank stats
                        self.bank_stats[bank] = {
                            "total_predictions": bank_data.get("total_predictions", 0),
                            "correct_predictions": bank_data.get("correct_predictions", 0),
                            "factor_accuracy": defaultdict(
                                lambda: {"correct": 0, "total": 0},
                                bank_data.get("factor_accuracy", {})
                            ),
                            # Load per-window accuracy (with defaults for missing windows)
                            "window_accuracy": {
                                w: bank_data.get("window_accuracy", {}).get(str(w), {"total": 0, "correct": 0})
                                for w in PREDICTION_WINDOWS
                            },
                            # Load per-method accuracy
                            "method_accuracy": bank_data.get("method_accuracy", {
                                "eta_first": {"total": 0, "correct": 0},
                            }),
                        }

                    # Legacy: load old global params if no per-bank data
                    if not saved.get("banks") and saved.get("params"):
                        self.bank_params[1] = copy.deepcopy(self.default_params)
                        for key, value in saved.get("params", {}).items():
                            if key == "stop_duration_by_floor":
                                self.bank_params[1][key] = {int(k): v for k, v in value.items()}
                            else:
                                self.bank_params[1][key] = value
                        self.bank_stats[1] = {
                            "total_predictions": saved.get("total_predictions", 0),
                            "correct_predictions": saved.get("correct_predictions", 0),
                            "factor_accuracy": defaultdict(
                                lambda: {"correct": 0, "total": 0},
                                saved.get("factor_accuracy", {})
                            ),
                            "window_accuracy": {w: {"total": 0, "correct": 0} for w in PREDICTION_WINDOWS},
                            "method_accuracy": {
                                "eta_first": {"total": 0, "correct": 0},
                            },
                        }

                    # Update global stats (aggregate)
                    self._update_global_stats()

                    # Backwards compat: point self.params to bank 1
                    if 1 in self.bank_params:
                        self.params = self.bank_params[1]

                    # Print per-window accuracy summary
                    window_summary = []
                    for bank, bank_stat in self.bank_stats.items():
                        wa = bank_stat.get("window_accuracy", {})
                        for w in PREDICTION_WINDOWS:
                            ws = wa.get(w, {})
                            if ws.get("total", 0) > 0:
                                pct = 100.0 * ws["correct"] / ws["total"]
                                window_summary.append(f"{w}s:{pct:.0f}%")
                        break  # Just show first bank for summary

                    print(f"Loaded learned parameters for {len(self.bank_params)} bank(s): "
                          f"{self.stats['total_predictions']} total predictions, {self.accuracy:.1f}% accuracy")
                    if window_summary:
                        print(f"  Per-window accuracy: {', '.join(window_summary)}")
        except Exception as e:
            print(f"Could not load learned params: {e}, using defaults")

    def _update_global_stats(self):
        """Update aggregated global stats from per-bank stats."""
        total = 0
        correct = 0
        for bank_stat in self.bank_stats.values():
            total += bank_stat.get("total_predictions", 0)
            correct += bank_stat.get("correct_predictions", 0)
        self.stats["total_predictions"] = total
        self.stats["correct_predictions"] = correct

    def save_params(self):
        """Save learned parameters to file (per-bank)."""
        try:
            LEARNING_DATA_DIR.mkdir(parents=True, exist_ok=True)

            # Build per-bank data
            banks_data = {}
            for bank, params in self.bank_params.items():
                bank_stat = self.bank_stats.get(bank, {})
                banks_data[str(bank)] = {
                    "params": params,
                    "total_predictions": bank_stat.get("total_predictions", 0),
                    "correct_predictions": bank_stat.get("correct_predictions", 0),
                    "factor_accuracy": dict(bank_stat.get("factor_accuracy", {})),
                    "window_accuracy": bank_stat.get("window_accuracy", {w: {"total": 0, "correct": 0} for w in PREDICTION_WINDOWS}),
                    "method_accuracy": bank_stat.get("method_accuracy", {
                        "eta_first": {"total": 0, "correct": 0},
                    }),
                }

            with open(LEARNING_DATA_FILE, 'w') as f:
                json.dump({
                    "banks": banks_data,
                    "total_predictions": self.stats["total_predictions"],
                    "correct_predictions": self.stats["correct_predictions"],
                    "updated_at": datetime.now().isoformat(),
                }, f, indent=2)
        except Exception as e:
            print(f"Could not save learned params: {e}")

    @property
    def accuracy(self) -> float:
        if self.stats["total_predictions"] == 0:
            return 0.0
        return 100.0 * self.stats["correct_predictions"] / self.stats["total_predictions"]

    def register_prediction(self, bank: int, floor: int, direction: str,
                            window_seconds: int, predicted_car: int, predicted_eta: float,
                            confidence: float, reason: str, car_states: dict, scoring: dict,
                            eta_first_car: int = None, eta_first_eta: float = None,
                            hall_calls_up: list = None, hall_calls_down: list = None):
        """Register or update a prediction at a specific time window with full state tracking."""
        key = (bank, floor, direction)

        # Threshold for considering an existing prediction "stale"
        # If a prediction exists but is older than this, a new hall call must have arrived
        # after the previous one was served (but outcome was missed)
        STALE_PREDICTION_THRESHOLD = 60.0  # seconds

        if key not in self.pending:
            # First prediction for this hall call
            self.pending[key] = PendingPrediction(
                floor=floor,
                direction=direction,
                bank=bank,
                timestamp=time.time(),
                car_states=copy.deepcopy(car_states),
                scoring_breakdown=copy.deepcopy(scoring),
            )
        elif window_seconds == 0:
            # Window 0 means a new hall call was detected
            # Check if existing prediction is stale (outcome was missed)
            existing = self.pending[key]
            age = time.time() - existing.timestamp
            if age > STALE_PREDICTION_THRESHOLD:
                print(f"[STALE] Replacing stale prediction for F{floor} {direction} "
                      f"(age={age:.1f}s > {STALE_PREDICTION_THRESHOLD}s)")
                # Replace with fresh prediction
                self.pending[key] = PendingPrediction(
                    floor=floor,
                    direction=direction,
                    bank=bank,
                    timestamp=time.time(),
                    car_states=copy.deepcopy(car_states),
                    scoring_breakdown=copy.deepcopy(scoring),
                )

        pred = self.pending[key]

        # Compute state deltas from previous window
        state_deltas = {}
        prev_windows = [w for w in pred.window_predictions.keys() if w < window_seconds]
        if prev_windows:
            prev_window = max(prev_windows)
            prev_states = pred.window_predictions[prev_window].car_states
            state_deltas = compute_state_deltas(prev_states, car_states)

            # Check if prediction changed
            prev_car = pred.window_predictions[prev_window].predicted_car
            prediction_changed = (prev_car != predicted_car)
        else:
            prediction_changed = True  # First window always counts as "changed"

        # Always record the window (we want state history even if prediction unchanged)
        now = time.time()

        # Extract ETA breakdown for the predicted car from scoring dict
        eta_breakdown = None
        if predicted_car in scoring:
            car_scoring = scoring[predicted_car]
            # New format: breakdown is the dict directly (has 'from_floor', 'travel', etc.)
            if 'from_floor' in car_scoring or 'travel' in car_scoring:
                eta_breakdown = car_scoring
            # Old format: breakdown was nested under 'eta_breakdown' key
            elif 'eta_breakdown' in car_scoring:
                eta_breakdown = car_scoring.get('eta_breakdown')

        pred.window_predictions[window_seconds] = WindowPrediction(
            window_seconds=window_seconds,
            predicted_car=predicted_car,
            predicted_eta=predicted_eta,
            confidence=confidence,
            timestamp=now,
            reason=reason,
            car_states=copy.deepcopy(car_states),
            scoring_breakdown=copy.deepcopy(scoring),
            state_deltas=state_deltas,
            eta_first_predicted_car=eta_first_car,
            eta_first_predicted_eta=eta_first_eta,
            eta_breakdown=eta_breakdown,  # Detailed ETA calculation breakdown
            hall_calls_up=hall_calls_up,
            hall_calls_down=hall_calls_down,
        )

        # Track ETA values for validation
        if predicted_eta is not None:
            # Set initial_eta only at window 0
            if window_seconds == 0:
                pred.initial_eta = predicted_eta
            # Set eta_at_2s only at window 2 (more stable than 0s)
            elif window_seconds == 2:
                pred.eta_at_2s = predicted_eta
            # Always update latest_eta and add to history
            pred.latest_eta = predicted_eta
            pred.eta_history.append((now, predicted_eta))

        # Update latest car states snapshot
        pred.car_states = copy.deepcopy(car_states)
        pred.scoring_breakdown = copy.deepcopy(scoring)

        return prediction_changed  # Return whether prediction changed (for logging)

    def record_outcome(self, bank: int, floor: int, direction: str, actual_car: int,
                       car_states: Optional[Dict] = None, hall_calls_up: Optional[List[int]] = None,
                       hall_calls_down: Optional[List[int]] = None):
        """Record the actual outcome of a dispatch and calculate per-window accuracy."""
        key = (bank, floor, direction)
        if key not in self.pending:
            return

        pred = self.pending.pop(key)
        actual_wait_time = time.time() - pred.timestamp

        # Capture "final" window at outcome time if car_states available
        # This captures the door-open state which may differ from the last 2-second window
        if car_states and pred.window_predictions:
            # Use a special "final" key to always capture door-open state
            # This ensures we see the actual serving state, not the pre-door-open state
            final_window_sec = int(actual_wait_time)

            # Build car_states_snapshot for final window
            car_states_snapshot = {}
            for cid, cstate in car_states.items():
                car_states_snapshot[cid] = {
                    "floor": cstate.get("floor"),
                    "motion": cstate.get("motion"),
                    "direction": cstate.get("direction"),
                    "door": cstate.get("door"),
                    "service_direction": cstate.get("service_direction"),
                    "selections": cstate.get("selections", []),
                    "is_parking": cstate.get("is_parking", False),
                    "stop_reason": cstate.get("stop_reason"),
                }

            # Check if override would trigger at final state
            latest_window = max(pred.window_predictions.keys())
            latest_pred_car = pred.window_predictions[latest_window].predicted_car
            override_car = check_slowing_override(floor, direction, car_states_snapshot, latest_pred_car)

            # Always record/update final window with door-open state
            # If window already exists, update it with the final (door-open) state
            existing_window = pred.window_predictions.get(final_window_sec)
            pred.window_predictions[final_window_sec] = WindowPrediction(
                window_seconds=final_window_sec,
                timestamp=time.time(),
                predicted_car=override_car if override_car else latest_pred_car,
                predicted_eta=0,  # At outcome, ETA is 0
                confidence=1.0 if override_car else (existing_window.confidence if existing_window else pred.window_predictions[latest_window].confidence),
                reason=f"[FINAL] override={override_car}" if override_car else "[FINAL] door-open",
                car_states=car_states_snapshot,
                hall_calls_up=hall_calls_up or [],
                hall_calls_down=hall_calls_down or [],
                eta_first_predicted_car=override_car if override_car else latest_pred_car,
                eta_first_predicted_eta=0,
            )

            # Update latest_eta to match [FINAL] window (ETA=0 at outcome)
            pred.latest_eta = 0

            # Always update eta_first tracking for final window
            final_eta_first_car = override_car if override_car else latest_pred_car
            pred.eta_first_final = final_eta_first_car
            pred.eta_first_by_window[final_window_sec] = final_eta_first_car

            # Track override if it changed the prediction
            if override_car and override_car != latest_pred_car:
                if not pred.override_triggered:
                    pred.override_triggered = True
                    pred.override_car = override_car
                    pred.override_window = final_window_sec
                    pred.pre_override_car = latest_pred_car

        # Get the latest prediction for overall accuracy
        latest_window = max(pred.window_predictions.keys()) if pred.window_predictions else 0
        latest_pred = pred.window_predictions.get(latest_window)
        if not latest_pred:
            return

        correct = (latest_pred.predicted_car == actual_car)

        # ═══════════════════════════════════════════════════════════════
        # NEW SUCCESS METRIC: Correct at 5s before service
        # ═══════════════════════════════════════════════════════════════
        # For calls with wait > 5s: check prediction at (actual_wait - 5) seconds
        # For fast calls (wait <= 5s): only use final prediction
        # This gives the user 5 seconds of "reliable" prediction before arrival
        is_fast_call = actual_wait_time <= 5.0
        if is_fast_call:
            # Fast call: use final prediction only
            service_minus_5s_window = latest_window
            pred_at_5s_before = latest_pred
        else:
            # Normal call: find prediction at 5s before service
            target_window = int(actual_wait_time - 5)
            # Find the latest prediction made at or before target_window
            active_windows = [w for w in pred.window_predictions.keys() if w <= target_window]
            if active_windows:
                service_minus_5s_window = max(active_windows)
                pred_at_5s_before = pred.window_predictions[service_minus_5s_window]
            else:
                # Fallback to earliest prediction
                service_minus_5s_window = min(pred.window_predictions.keys())
                pred_at_5s_before = pred.window_predictions[service_minus_5s_window]

        correct_at_5s_before = (pred_at_5s_before.predicted_car == actual_car)

        # Calculate ETA accuracy at 5s before service
        eta_at_5s_before = pred_at_5s_before.predicted_eta
        actual_remaining_at_5s = max(0, actual_wait_time - service_minus_5s_window)
        eta_error_at_5s = eta_at_5s_before - actual_remaining_at_5s if eta_at_5s_before is not None else None

        # Update per-bank stats (overall) - now using the new metric
        bank_stats = self.get_stats(bank)
        bank_stats["total_predictions"] += 1
        if correct_at_5s_before:
            bank_stats["correct_predictions"] += 1

        # Track per-window accuracy
        # For each window, find what prediction was active at that time
        window_results = {}
        for window in PREDICTION_WINDOWS:
            # Find the prediction that was active at this window
            # (the latest prediction made at or before this window)
            active_windows = [w for w in pred.window_predictions.keys() if w <= window]
            if active_windows:
                active_window = max(active_windows)
                window_pred = pred.window_predictions[active_window]
                window_correct = (window_pred.predicted_car == actual_car)
                window_results[window] = {
                    "predicted_car": window_pred.predicted_car,
                    "correct": window_correct,
                }
                # Update window accuracy stats
                bank_stats["window_accuracy"][window]["total"] += 1
                if window_correct:
                    bank_stats["window_accuracy"][window]["correct"] += 1

        # Track per-method accuracy (ETA-first and ML) - both initial and final
        method_results = {}
        for method, initial_pred, final_pred, by_window in [
            ("eta_first", pred.eta_first_initial, pred.eta_first_final, pred.eta_first_by_window),
            ("ml", pred.ml_initial, pred.ml_final, pred.ml_by_window),
        ]:
            # Derive from by_window if not set (fallback for reliability)
            if initial_pred is None and by_window and 0 in by_window:
                initial_pred = by_window[0]
            if final_pred is None and by_window and latest_window in by_window:
                final_pred = by_window[latest_window]

            # Second fallback: derive from window_predictions if by_window also empty
            if initial_pred is None and pred.window_predictions:
                wp_0 = pred.window_predictions.get(0)
                if wp_0 and wp_0.eta_first_predicted_car is not None:
                    initial_pred = wp_0.eta_first_predicted_car
            if final_pred is None and pred.window_predictions:
                wp_latest = pred.window_predictions.get(latest_window)
                if wp_latest and wp_latest.eta_first_predicted_car is not None:
                    final_pred = wp_latest.eta_first_predicted_car
            result = {}
            # Track initial (0s) prediction
            if initial_pred is not None:
                initial_correct = (initial_pred == actual_car)
                result["initial"] = initial_pred
                result["initial_correct"] = initial_correct
                # Initialize stats structure if needed
                if f"{method}_initial" not in bank_stats["method_accuracy"]:
                    bank_stats["method_accuracy"][f"{method}_initial"] = {"total": 0, "correct": 0}
                bank_stats["method_accuracy"][f"{method}_initial"]["total"] += 1
                if initial_correct:
                    bank_stats["method_accuracy"][f"{method}_initial"]["correct"] += 1
            # Track mid prediction (at window 10s, or closest to half of final_window)
            if by_window:
                # Pick window ~10s or halfway point
                target_mid_window = max(10, latest_window // 2) if latest_window > 10 else 10
                # Find closest window we have
                mid_window_key = min(by_window.keys(), key=lambda w: abs(w - target_mid_window), default=None)
                if mid_window_key is not None and mid_window_key not in (0, latest_window):
                    mid_pred_car = by_window[mid_window_key]
                    mid_correct = (mid_pred_car == actual_car)
                    result["mid"] = mid_pred_car
                    result["mid_correct"] = mid_correct
                    result["mid_window"] = mid_window_key
            # Track final prediction
            if final_pred is not None:
                final_correct = (final_pred == actual_car)
                result["final"] = final_pred
                result["final_correct"] = final_correct
                # Initialize stats structure if needed
                if f"{method}_final" not in bank_stats["method_accuracy"]:
                    bank_stats["method_accuracy"][f"{method}_final"] = {"total": 0, "correct": 0}
                bank_stats["method_accuracy"][f"{method}_final"]["total"] += 1
                if final_correct:
                    bank_stats["method_accuracy"][f"{method}_final"]["correct"] += 1
            # Calculate first_correct_window: earliest window that predicted the actual car
            if by_window:
                first_correct_window = None
                for window in sorted(by_window.keys()):
                    if by_window[window] == actual_car:
                        first_correct_window = window
                        break
                result["first_correct_window"] = first_correct_window
            if result:
                method_results[method] = result

        # Update global stats
        self._update_global_stats()

        # Log decision to JSONL (with full window history)
        self._log_decision(pred, actual_car, correct, window_results, actual_wait_time,
                          correct_at_5s_before=correct_at_5s_before,
                          is_fast_call=is_fast_call,
                          eta_at_5s_before=eta_at_5s_before,
                          eta_error_at_5s=eta_error_at_5s,
                          service_minus_5s_window=service_minus_5s_window)

        # Log to InfluxDB (use placed timestamp for accurate time display)
        write_outcome_to_influx(
            bank=bank, floor=floor, direction=direction,
            predicted_car=latest_pred.predicted_car, actual_car=actual_car,
            predicted_eta=pred.initial_eta, actual_wait_time=actual_wait_time,
            correct=correct, reason=latest_pred.reason,
            placed_timestamp=pred.timestamp,
            correct_at_5s_before=correct_at_5s_before,
            is_fast_call=is_fast_call,
            eta_at_5s_before=eta_at_5s_before,
            eta_error_at_5s=eta_error_at_5s,
            service_minus_5s_window=service_minus_5s_window
        )

        # Track recently served call for debouncing re-presses
        served_dict = state.bank1_served_by_car if bank == 1 else state.bank2_served_by_car
        served_dict[(floor, direction)] = (actual_car, time.time())

        # Write per-window accuracy to InfluxDB
        write_window_accuracy_to_influx(bank, bank_stats["window_accuracy"])

        # Report per-bank accuracy
        write_accuracy_to_influx(
            bank=bank,
            total=bank_stats["total_predictions"],
            correct=bank_stats["correct_predictions"]
        )

        # Get mid ETA from window_predictions
        mid_eta = None
        mid_window = 0
        eta_first_result = method_results.get("eta_first", {})
        mid_window_key = eta_first_result.get("mid_window")
        if mid_window_key is not None and mid_window_key in pred.window_predictions:
            mid_eta = pred.window_predictions[mid_window_key].predicted_eta
            mid_window = mid_window_key

        # Write per-method outcomes and accuracy to InfluxDB (use placed timestamp for accurate time display)
        write_method_outcome_to_influx(bank, floor, direction, actual_car, method_results,
                                       pred.override_triggered, pred.override_car,
                                       initial_eta=pred.initial_eta, eta_at_2s=pred.eta_at_2s,
                                       mid_eta=mid_eta, final_eta=pred.latest_eta,
                                       actual_wait_time=actual_wait_time, mid_window=mid_window,
                                       final_window=latest_window,
                                       alerts=pred.alerts,
                                       placed_timestamp=pred.timestamp)
        write_method_accuracy_to_influx(bank, bank_stats["method_accuracy"])

        # Print outcome with per-window breakdown
        total_preds = bank_stats["total_predictions"]
        bank_accuracy = 100.0 * bank_stats["correct_predictions"] / total_preds if total_preds > 0 else 0.0
        status = "✓" if correct else "✗"

        # Build per-window accuracy string
        window_str = []
        for w in PREDICTION_WINDOWS:
            wa = bank_stats["window_accuracy"][w]
            if wa["total"] > 0:
                pct = 100.0 * wa["correct"] / wa["total"]
                window_str.append(f"{w}s:{pct:.0f}%")

        # Build method comparison string (initial -> final) with first correct window
        method_str = []
        for method in ["eta_first"]:
            result = method_results.get(method)
            if result:
                prefix = "E"
                initial = result.get("initial")
                final = result.get("final")
                first_correct = result.get("first_correct_window")
                fcw_str = f"@{first_correct}s" if first_correct is not None else "never"
                if initial is not None and final is not None:
                    i_mark = "✓" if result.get("initial_correct") else "✗"
                    f_mark = "✓" if result.get("final_correct") else "✗"
                    if initial == final:
                        method_str.append(f"{prefix}=Car{initial}{i_mark}({fcw_str})")
                    else:
                        method_str.append(f"{prefix}={initial}{i_mark}→{final}{f_mark}({fcw_str})")
                elif initial is not None:
                    i_mark = "✓" if result.get("initial_correct") else "✗"
                    method_str.append(f"{prefix}=Car{initial}{i_mark}({fcw_str})")

        # Build method accuracy string (initial / final)
        method_acc_str = []
        for method in ["eta_first"]:
            mi_key = f"{method}_initial"
            mf_key = f"{method}_final"
            mi = bank_stats["method_accuracy"].get(mi_key, {"total": 0, "correct": 0})
            mf = bank_stats["method_accuracy"].get(mf_key, {"total": 0, "correct": 0})
            if mi["total"] > 0 and mf["total"] > 0:
                i_pct = 100.0 * mi["correct"] / mi["total"]
                f_pct = 100.0 * mf["correct"] / mf["total"]
                label = "E"
                method_acc_str.append(f"{label}:{i_pct:.0f}%/{f_pct:.0f}%")

        # Build ETA accuracy string
        eta_str = ""
        if eta_error_at_5s is not None:
            sign = "+" if eta_error_at_5s > 0 else ""
            eta_str = f", ETA@5s: {sign}{eta_error_at_5s:.1f}s"

        # Use correct_at_5s_before as primary metric for status
        status_5s = "✓" if correct_at_5s_before else "✗"
        fast_tag = " [fast]" if is_fast_call else ""

        print(f"  {status_5s} Bank{bank} F{floor} {direction.upper()}: {', '.join(method_str)}, actual=Car{actual_car}{fast_tag}{eta_str}")
        print(f"    Accuracy (5s before): {bank_accuracy:.1f}% ({bank_stats['correct_predictions']}/{total_preds})")
        if method_acc_str:
            print(f"    Method accuracy (initial/final): {', '.join(method_acc_str)}")

        # Save params periodically
        if bank_stats["total_predictions"] % 10 == 0:
            self.save_params()

    def _log_decision(self, pred: PendingPrediction, actual_car: int, correct: bool,
                       window_results: dict, actual_wait_time: float,
                       correct_at_5s_before: bool = None, is_fast_call: bool = None,
                       eta_at_5s_before: float = None, eta_error_at_5s: float = None,
                       service_minus_5s_window: int = None):
        """Log decision to JSONL file with full window history including states and deltas."""
        try:
            LEARNING_DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(DECISIONS_LOG_FILE, 'a') as f:
                # Build window predictions log with full state history
                window_preds = {}
                for w, wp in pred.window_predictions.items():
                    window_preds[str(w)] = {
                        # ETA-first prediction (published)
                        "predicted_car": wp.predicted_car,
                        "predicted_eta": wp.predicted_eta,
                        "confidence": wp.confidence,
                        "reason": wp.reason,
                        "correct": window_results.get(w, {}).get("correct"),
                        # ETA-first prediction at this window
                        "eta_first_predicted_car": wp.eta_first_predicted_car,
                        "eta_first_predicted_eta": wp.eta_first_predicted_eta,
                        # Full state snapshot at this window
                        "car_states": wp.car_states,
                        "scoring_breakdown": wp.scoring_breakdown,
                        # What changed since previous window
                        "state_deltas": wp.state_deltas,
                        # ETA breakdown for the predicted car
                        "eta_breakdown": wp.eta_breakdown,
                        # Hall calls at this window (for debugging visibility)
                        "hall_calls_up": wp.hall_calls_up,
                        "hall_calls_down": wp.hall_calls_down,
                    }

                # Summarize key state transitions across all windows
                state_transitions = self._summarize_state_transitions(pred)

                # Derive eta_first initial/final from by_window if not set directly
                eta_first_initial = pred.eta_first_initial
                eta_first_final = pred.eta_first_final
                eta_first_by_window = pred.eta_first_by_window if pred.eta_first_by_window else {}

                # Fallback: derive from window predictions if not set
                if eta_first_initial is None and pred.window_predictions:
                    wp_0 = pred.window_predictions.get(0)
                    if wp_0 and wp_0.eta_first_predicted_car is not None:
                        eta_first_initial = wp_0.eta_first_predicted_car

                if eta_first_final is None and pred.window_predictions:
                    latest_w = max(pred.window_predictions.keys())
                    wp_latest = pred.window_predictions.get(latest_w)
                    if wp_latest and wp_latest.eta_first_predicted_car is not None:
                        eta_first_final = wp_latest.eta_first_predicted_car

                # Build by_window from window predictions if empty
                if not eta_first_by_window:
                    for w, wp in pred.window_predictions.items():
                        if wp.eta_first_predicted_car is not None:
                            eta_first_by_window[w] = wp.eta_first_predicted_car

                record = {
                    "timestamp": pred.timestamp,
                    "bank": pred.bank,
                    "floor": pred.floor,
                    "direction": pred.direction,
                    "actual_car": actual_car,
                    "actual_wait_time": actual_wait_time,
                    "final_correct": correct,
                    "window_predictions": window_preds,
                    "window_results": {str(k): v for k, v in window_results.items()},
                    # ETA-first method tracking
                    "eta_first_initial": eta_first_initial,
                    "eta_first_final": eta_first_final,
                    "eta_first_by_window": eta_first_by_window if eta_first_by_window else None,
                    # Latest car states (for backwards compat)
                    "car_states": pred.car_states,
                    "scoring": pred.scoring_breakdown,
                    # Summary of what changed during prediction windows
                    "state_transitions": state_transitions,
                    # Override tracking
                    "override_triggered": pred.override_triggered,
                    "override_car": pred.override_car,
                    "override_window": pred.override_window,
                    "pre_override_car": pred.pre_override_car,
                    # Alerts that occurred during tracking
                    "alerts": pred.alerts if pred.alerts else None,
                    # New success metrics (5s before service)
                    "correct_at_5s_before": correct_at_5s_before,
                    "is_fast_call": is_fast_call,
                    "eta_at_5s_before": eta_at_5s_before,
                    "eta_error_at_5s": round(eta_error_at_5s, 1) if eta_error_at_5s is not None else None,
                    "service_minus_5s_window": service_minus_5s_window,
                }
                f.write(json.dumps(record) + "\n")
        except Exception as e:
            print(f"Could not log decision: {e}")

    def _summarize_state_transitions(self, pred: PendingPrediction) -> dict:
        """Summarize key state transitions across all windows for analysis."""
        summary = {
            "cars_that_committed": [],  # Cars that set service_direction during windows
            "cars_that_moved": [],  # Cars that changed floors
            "prediction_changes": [],  # When predictions changed
        }

        prev_pred_car = None
        for w in sorted(pred.window_predictions.keys()):
            wp = pred.window_predictions[w]

            # Track prediction changes
            if prev_pred_car is not None and wp.predicted_car != prev_pred_car:
                summary["prediction_changes"].append({
                    "window": w,
                    "from_car": prev_pred_car,
                    "to_car": wp.predicted_car,
                })
            prev_pred_car = wp.predicted_car

            # Check deltas for key signals
            for car_id, delta in wp.state_deltas.items():
                if delta.get("committed_to_serve"):
                    summary["cars_that_committed"].append({
                        "car": car_id,
                        "window": w,
                        "direction": delta["committed_to_serve"],
                    })
                if delta.get("floor_changed"):
                    summary["cars_that_moved"].append({
                        "car": car_id,
                        "window": w,
                        "from": delta.get("floor_from"),
                        "to": delta.get("floor_to"),
                    })

        return summary

    def cleanup_stale_predictions(self, max_age_seconds: float = 600) -> int:
        """
        Remove pending predictions older than max_age_seconds without an outcome.

        Args:
            max_age_seconds: Maximum age in seconds before prediction is considered stale (default 10 min)

        Returns:
            Number of stale predictions removed
        """
        now = time.time()
        stale_keys = []

        for key, pred in self.pending.items():
            age = now - pred.timestamp
            if age > max_age_seconds:
                stale_keys.append((key, age))

        for key, age in stale_keys:
            pred = self.pending.pop(key)
            bank, floor, direction = key
            print(f"[CLEANUP] Removed stale prediction: Bank{bank} F{floor} {direction.upper()} "
                  f"(age={age:.0f}s, no outcome received)")

        return len(stale_keys)


# ═══════════════════════════════════════════════════════════════════════════
# Training Data Collector
# ═══════════════════════════════════════════════════════════════════════════

@dataclass
class TrackedHallCall:
    """A hall call being tracked for training data."""
    bank: int
    floor: int
    direction: str
    timestamp: float
    # Snapshots at 1-second intervals: elapsed_seconds -> car_states
    snapshots: Dict[int, Dict[int, dict]] = field(default_factory=dict)
    # Other hall calls active when this call was made
    other_hall_calls: Dict[str, List[int]] = field(default_factory=dict)
    # Last snapshot time
    last_snapshot_time: float = 0.0


class TrainingDataCollector:
    """Collects clean training data for dispatch prediction learning."""

    def __init__(self):
        self.tracked_calls: Dict[Tuple[int, int, str], TrackedHallCall] = {}
        self.records_written = 0
        # Ensure data directory exists
        LEARNING_DATA_DIR.mkdir(parents=True, exist_ok=True)

    def start_tracking(self, bank: int, floor: int, direction: str,
                       car_states: Dict[int, dict], hall_calls_up: List[int],
                       hall_calls_down: List[int]):
        """Start tracking a new hall call."""
        key = (bank, floor, direction)
        if key in self.tracked_calls:
            return  # Already tracking

        now = time.time()

        # Filter out this call from "other" hall calls
        other_up = [f for f in hall_calls_up if not (f == floor and direction == "up")]
        other_down = [f for f in hall_calls_down if not (f == floor and direction == "down")]

        tracked = TrackedHallCall(
            bank=bank,
            floor=floor,
            direction=direction,
            timestamp=now,
            other_hall_calls={"up": other_up, "down": other_down},
            last_snapshot_time=now,
        )

        # Capture initial snapshot (t=0)
        tracked.snapshots[0] = self._snapshot_car_states(car_states)

        self.tracked_calls[key] = tracked

    def capture_snapshot(self, car_states: Dict[int, dict]):
        """Capture state snapshots for all tracked calls (called every second)."""
        now = time.time()

        for key, tracked in list(self.tracked_calls.items()):
            elapsed = int(now - tracked.timestamp)

            # Only capture if we haven't captured this second yet
            if elapsed > 0 and elapsed not in tracked.snapshots:
                tracked.snapshots[elapsed] = self._snapshot_car_states(car_states)
                tracked.last_snapshot_time = now

    def _snapshot_car_states(self, car_states: Dict[int, dict]) -> Dict[int, dict]:
        """Create a clean snapshot of car states."""
        snapshot = {}
        for car_id, state in car_states.items():
            snapshot[car_id] = {
                "floor": state.get("floor"),
                "motion": state.get("motion"),
                "direction": state.get("direction"),
                "service_direction": state.get("service_direction"),
                "selections": list(state.get("selections", [])),
                "is_parking": state.get("is_parking", False),
                "stop_reason": state.get("stop_reason"),
            }
        return snapshot

    def record_outcome(self, bank: int, floor: int, direction: str,
                       serving_car: int, car_states: Dict[int, dict]):
        """Record the outcome when a hall call is served."""
        key = (bank, floor, direction)
        if key not in self.tracked_calls:
            return

        tracked = self.tracked_calls.pop(key)
        now = time.time()
        wait_time = now - tracked.timestamp

        # Capture final snapshot
        final_elapsed = int(wait_time)
        if final_elapsed not in tracked.snapshots:
            tracked.snapshots[final_elapsed] = self._snapshot_car_states(car_states)

        # Write training record
        self._write_record(tracked, serving_car, wait_time)

    def cancel_tracking(self, bank: int, floor: int, direction: str):
        """Cancel tracking for a hall call (cleared without being served)."""
        key = (bank, floor, direction)
        self.tracked_calls.pop(key, None)

    def _write_record(self, tracked: TrackedHallCall, serving_car: int, wait_time: float):
        """Write a training record to the JSONL file."""
        try:
            record = {
                "timestamp": tracked.timestamp,
                "datetime": datetime.fromtimestamp(tracked.timestamp).isoformat(),
                "bank": tracked.bank,
                "floor": tracked.floor,
                "direction": tracked.direction,
                "other_hall_calls": tracked.other_hall_calls,
                # State snapshots at each second (0, 1, 2, ...)
                "snapshots": {str(k): v for k, v in sorted(tracked.snapshots.items())},
                "num_snapshots": len(tracked.snapshots),
                # Outcome
                "outcome": {
                    "serving_car": serving_car,
                    "wait_time": round(wait_time, 2),
                },
            }

            with open(TRAINING_DATA_FILE, 'a') as f:
                f.write(json.dumps(record) + "\n")

            self.records_written += 1
            if self.records_written % 10 == 0:
                print(f"  [Training] {self.records_written} records written to {TRAINING_DATA_FILE.name}")

        except Exception as e:
            print(f"Error writing training record: {e}")

    def get_stats(self) -> dict:
        """Get collector statistics."""
        return {
            "records_written": self.records_written,
            "currently_tracking": len(self.tracked_calls),
        }

    def cleanup_stale_tracking(self, max_age_seconds: float = 600) -> int:
        """
        Remove tracked calls older than max_age_seconds without an outcome.

        Args:
            max_age_seconds: Maximum age in seconds before tracking is considered stale (default 10 min)

        Returns:
            Number of stale tracked calls removed
        """
        now = time.time()
        stale_keys = []

        for key, tracked in self.tracked_calls.items():
            age = now - tracked.timestamp
            if age > max_age_seconds:
                stale_keys.append((key, age))

        for key, age in stale_keys:
            self.tracked_calls.pop(key)
            bank, floor, direction = key
            print(f"[CLEANUP] Removed stale tracking: Bank{bank} F{floor} {direction.upper()} "
                  f"(age={age:.0f}s, no outcome received)")

        return len(stale_keys)


# Global learning engine instance
learning = PredictionTracker()  # legacy variable name — see PredictionTracker docstring

# Global training data collector
training_collector = TrainingDataCollector()

# Use learning engine's params
PREDICTION_PARAMS = learning.params


# ═══════════════════════════════════════════════════════════════════════════
# InfluxDB Writers
# ═══════════════════════════════════════════════════════════════════════════

def generate_prediction_reason(breakdown: dict, car_floor: int, call_floor: int, car_motion: str) -> str:
    """Generate a human-readable reason for the prediction."""
    reasons = []

    # En-route signals (highest priority - these are strong indicators)
    if breakdown.get("actively_approaching"):
        reasons.append("en-route, will pass")
    elif breakdown.get("will_pass"):
        reasons.append("will pass by")
    elif breakdown.get("passed_floor"):
        reasons.append("passed floor")

    # Committed to serve (strong signal)
    if breakdown.get("committed_to_serve_bonus", 0) > 0:
        reasons.append(f"serving {breakdown.get('committed_direction', 'this dir')}")

    # Check if idle (important factor)
    if breakdown.get("idle_bonus", 0) > 0:
        reasons.append(f"idle at F{car_floor}")

    # Check for lobby parking penalty
    if breakdown.get("lobby_parking_penalty", 0) < 0:
        reasons.append("parked at lobby")

    # Distance info (only if not already covered by en-route)
    if not breakdown.get("will_pass") and not breakdown.get("actively_approaching"):
        distance = breakdown.get("distance", 0)
        if distance == 0:
            reasons.append("at floor")
        elif distance <= 2:
            reasons.append(f"{distance} floor{'s' if distance > 1 else ''} away")

    # Direction match/mismatch
    if breakdown.get("direction_mismatch"):
        reasons.append("wrong direction")
    elif breakdown.get("committed_wrong_direction_penalty", 0) < 0:
        reasons.append("committed opposite")

    # Stops (load proxy)
    stops_raw = breakdown.get("stops", 0)
    stops = stops_raw.get("total_stops", 0) if isinstance(stops_raw, dict) else stops_raw
    if stops == 0:
        reasons.append("no stops")
    elif stops >= 3:
        reasons.append(f"{stops} stops queued")

    if not reasons:
        reasons.append(f"best score ({breakdown.get('total_score', 0):.0f})")

    return ", ".join(reasons[:3])  # Limit to 3 reasons


def write_prediction_to_influx(pred: 'Prediction', bank: int, reason: str = "", is_update: bool = False):
    """Write a prediction event to InfluxDB."""
    if not influx_write_api:
        return

    try:
        point = (
            Point("dispatch_predictions")
            .tag("bank", str(bank))
            .tag("floor", str(pred.floor))
            .tag("direction", pred.direction)
            .tag("predicted_car", str(pred.predicted_car))
            .tag("is_update", str(is_update).lower())
            .field("eta_seconds", float(pred.eta_seconds))
            .field("confidence", float(pred.confidence))
            .field("reason", reason)
            .time(datetime.utcnow())
        )
        influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)
    except Exception as e:
        print(f"InfluxDB write error (prediction): {e}")


def write_outcome_to_influx(bank: int, floor: int, direction: str,
                            predicted_car: int, actual_car: int,
                            predicted_eta: float, actual_wait_time: float,
                            correct: bool, reason: str = "",
                            placed_timestamp: float = None,
                            correct_at_5s_before: bool = None,
                            is_fast_call: bool = None,
                            eta_at_5s_before: float = None,
                            eta_error_at_5s: float = None,
                            service_minus_5s_window: int = None):
    """Write a prediction outcome to InfluxDB.

    Args:
        placed_timestamp: Unix timestamp when hall call was placed (for accurate time display)
        correct_at_5s_before: Was prediction correct 5s before service? (primary success metric)
        is_fast_call: Was wait time <= 5s? (for fast calls, only final prediction counts)
        eta_at_5s_before: Predicted ETA at 5s before service
        eta_error_at_5s: ETA error at 5s before service (predicted - actual remaining)
        service_minus_5s_window: Window used for 5s-before calculation
    """
    if not influx_write_api:
        return

    try:
        # Use placed_timestamp if provided, otherwise current time
        if placed_timestamp:
            point_time = datetime.utcfromtimestamp(placed_timestamp)
        else:
            point_time = datetime.utcnow()

        point = (
            Point("dispatch_outcomes")
            .tag("bank", str(bank))
            .tag("floor", str(floor))
            .tag("direction", direction)
            .tag("predicted_car", str(predicted_car))
            .tag("actual_car", str(actual_car))
            .tag("correct", str(correct).lower())
            .field("predicted_eta", float(predicted_eta))
            .field("actual_wait_time", float(actual_wait_time))
            .field("correct_int", 1 if correct else 0)
            .field("reason", reason)
        )

        # Add new success metrics
        if correct_at_5s_before is not None:
            point = point.field("correct_at_5s_before", 1 if correct_at_5s_before else 0)
            point = point.tag("correct_5s", str(correct_at_5s_before).lower())
        if is_fast_call is not None:
            point = point.field("is_fast_call", 1 if is_fast_call else 0)
        if eta_at_5s_before is not None:
            point = point.field("eta_at_5s_before", float(eta_at_5s_before))
        if eta_error_at_5s is not None:
            point = point.field("eta_error_at_5s", float(eta_error_at_5s))
        if service_minus_5s_window is not None:
            point = point.field("service_minus_5s_window", service_minus_5s_window)

        # Calculate initial ETA error for comparison
        if predicted_eta is not None:
            point = point.field("initial_eta_error", float(predicted_eta - actual_wait_time))

        point = point.time(point_time)
        influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)
    except Exception as e:
        print(f"InfluxDB write error (outcome): {e}")


def write_accuracy_to_influx(bank: int, total: int, correct: int):
    """Write current accuracy stats to InfluxDB."""
    if not influx_write_api or total == 0:
        return

    try:
        accuracy_pct = 100.0 * correct / total
        point = (
            Point("prediction_accuracy")
            .tag("bank", str(bank))
            .field("total_predictions", total)
            .field("correct_predictions", correct)
            .field("accuracy_pct", accuracy_pct)
            .time(datetime.utcnow())
        )
        influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)
    except Exception as e:
        print(f"InfluxDB write error (accuracy): {e}")


def write_window_accuracy_to_influx(bank: int, window_accuracy: Dict[int, Dict]):
    """Write per-window accuracy stats to InfluxDB."""
    if not influx_write_api:
        return

    try:
        now = datetime.utcnow()
        for window_seconds, stats in window_accuracy.items():
            total = stats.get("total", 0)
            if total == 0:
                continue
            correct = stats.get("correct", 0)
            accuracy_pct = 100.0 * correct / total
            point = (
                Point("prediction_window_accuracy")
                .tag("bank", str(bank))
                .tag("window_seconds", str(window_seconds))
                .field("total_predictions", total)
                .field("correct_predictions", correct)
                .field("accuracy_pct", accuracy_pct)
                .time(now)
            )
            influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)
    except Exception as e:
        print(f"InfluxDB write error (window accuracy): {e}")


def write_method_outcome_to_influx(bank: int, floor: int, direction: str,
                                    actual_car: int, method_results: Dict[str, Dict],
                                    override_triggered: bool = False, override_car: int = None,
                                    initial_eta: float = None, eta_at_2s: float = None,
                                    mid_eta: float = None, final_eta: float = None,
                                    actual_wait_time: float = None, mid_window: int = 0, final_window: int = 0,
                                    alerts: List[dict] = None,
                                    placed_timestamp: float = None):
    """Write each prediction method's outcome to InfluxDB for comparison (initial, mid, and final).

    Args:
        placed_timestamp: Unix timestamp when hall call was placed (for accurate time display)
        eta_at_2s: ETA at 2s window (more stable than initial 0s window)
    """
    if not influx_write_api:
        return

    try:
        # Use placed_timestamp if provided, otherwise current time
        if placed_timestamp:
            point_time = datetime.utcfromtimestamp(placed_timestamp)
        else:
            point_time = datetime.utcnow()
        for method, result in method_results.items():
            first_correct = result.get("first_correct_window")  # May be None if never correct

            # Write initial prediction if available
            initial_pred = result.get("initial")
            if initial_pred is not None:
                initial_correct = result.get("initial_correct", False)
                point = (
                    Point("method_outcomes")
                    .tag("bank", str(bank))
                    .tag("floor", str(floor))
                    .tag("direction", direction)
                    .tag("actual_car", str(actual_car))
                    .tag("method", method)
                    .tag("timing", "initial")  # 0s prediction
                    .field("predicted_car", initial_pred)
                    .field("correct_int", 1 if initial_correct else 0)
                )
                # Add first_correct_window if method ever got it right (-1 = never correct)
                if first_correct is not None:
                    point = point.field("first_correct_window", first_correct)
                else:
                    point = point.field("first_correct_window", -1)
                # Add override info
                point = point.field("override_triggered", 1 if override_triggered else 0)
                if override_car is not None:
                    point = point.field("override_car", override_car)
                # Add ETA fields for initial point
                if initial_eta is not None:
                    point = point.field("initial_eta", initial_eta)
                if actual_wait_time is not None:
                    point = point.field("actual_wait_time", actual_wait_time)
                    if initial_eta is not None:
                        # eta_error: positive = overestimate (predicted longer than actual)
                        point = point.field("initial_eta_error", initial_eta - actual_wait_time)
                # Add 2s window ETA (more stable than 0s)
                if eta_at_2s is not None:
                    point = point.field("eta_at_2s", eta_at_2s)
                    if actual_wait_time is not None:
                        # Compare to remaining time at 2s mark
                        actual_remaining_at_2s = max(0, actual_wait_time - 2)
                        point = point.field("eta_at_2s_error", eta_at_2s - actual_remaining_at_2s)
                # Add alert info
                if alerts:
                    point = point.field("alert_count", len(alerts))
                point = point.time(point_time)
                influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)

            # Write mid prediction if available (intermediate point)
            mid_pred = result.get("mid")
            if mid_pred is not None:
                mid_correct = result.get("mid_correct", False)
                point = (
                    Point("method_outcomes")
                    .tag("bank", str(bank))
                    .tag("floor", str(floor))
                    .tag("direction", direction)
                    .tag("actual_car", str(actual_car))
                    .tag("method", method)
                    .tag("timing", "mid")  # Mid-point prediction
                    .field("predicted_car", mid_pred)
                    .field("correct_int", 1 if mid_correct else 0)
                )
                # Add ETA fields for mid point
                if mid_eta is not None:
                    point = point.field("mid_eta", mid_eta)
                    point = point.field("mid_window", mid_window)
                if actual_wait_time is not None:
                    # Calculate actual remaining time at mid window
                    actual_remaining_at_mid = float(max(0, actual_wait_time - mid_window))
                    point = point.field("actual_remaining_at_mid", actual_remaining_at_mid)
                    if mid_eta is not None:
                        # Error: compare mid ETA to actual remaining time at that point
                        mid_eta_error = mid_eta - actual_remaining_at_mid
                        point = point.field("mid_eta_error", mid_eta_error)
                point = point.time(point_time)
                influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)

            # Write final prediction if available
            final_pred = result.get("final")
            if final_pred is not None:
                final_correct = result.get("final_correct", False)
                point = (
                    Point("method_outcomes")
                    .tag("bank", str(bank))
                    .tag("floor", str(floor))
                    .tag("direction", direction)
                    .tag("actual_car", str(actual_car))
                    .tag("method", method)
                    .tag("timing", "final")  # Last prediction before outcome
                    .field("predicted_car", final_pred)
                    .field("correct_int", 1 if final_correct else 0)
                )
                # Add first_correct_window if method ever got it right (-1 = never correct)
                if first_correct is not None:
                    point = point.field("first_correct_window", first_correct)
                else:
                    point = point.field("first_correct_window", -1)
                # Add ETA fields for final point
                if final_eta is not None:
                    point = point.field("final_eta", final_eta)
                if actual_wait_time is not None:
                    point = point.field("actual_wait_time", actual_wait_time)
                    # Add final window info for error calculation
                    point = point.field("final_window", final_window)
                    # Calculate actual remaining time at final window
                    actual_remaining_at_final = float(max(0, actual_wait_time - final_window))
                    point = point.field("actual_remaining_at_final", actual_remaining_at_final)
                    if final_eta is not None:
                        # Old error (vs total wait) - kept for backwards compatibility
                        point = point.field("final_eta_error", final_eta - actual_wait_time)
                        # Corrected error: compare final ETA to actual remaining time at that point
                        # positive = overestimate (predicted longer than actual remaining)
                        final_eta_error_corrected = final_eta - actual_remaining_at_final
                        point = point.field("final_eta_error_corrected", final_eta_error_corrected)
                point = point.time(point_time)
                influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)
    except Exception as e:
        print(f"InfluxDB write error (method outcome): {e}")


def write_method_accuracy_to_influx(bank: int, method_accuracy: Dict[str, Dict]):
    """Write per-method accuracy stats to InfluxDB (initial and final)."""
    if not influx_write_api:
        return

    try:
        now = datetime.utcnow()
        for method_key, stats in method_accuracy.items():
            total = stats.get("total", 0)
            if total == 0:
                continue
            correct = stats.get("correct", 0)
            accuracy_pct = 100.0 * correct / total

            # Parse method_key like "eta_first_initial" -> method="eta_first", timing="initial"
            if "_" in method_key:
                method, timing = method_key.rsplit("_", 1)
            else:
                method, timing = method_key, "unknown"

            point = (
                Point("prediction_method_accuracy")
                .tag("bank", str(bank))
                .tag("method", method)  # "eta_first"
                .tag("timing", timing)  # "initial" or "final"
                .field("total_predictions", total)
                .field("correct_predictions", correct)
                .field("accuracy_pct", accuracy_pct)
                .time(now)
            )
            influx_write_api.write(bucket=INFLUXDB_BUCKET, record=point)
    except Exception as e:
        print(f"InfluxDB write error (method accuracy): {e}")


# ═══════════════════════════════════════════════════════════════════════════
# Predictor State
# ═══════════════════════════════════════════════════════════════════════════

class PredictorState:
    """Maintains state for prediction."""

    def __init__(self):
        # All cars (Bank 1: 1,2,3 and Bank 2: 4)
        self.elevators: Dict[int, ElevatorState] = {
            1: ElevatorState(car_id=1),
            2: ElevatorState(car_id=2),
            3: ElevatorState(car_id=3),
            4: ElevatorState(car_id=4),
        }

        # Active hall calls by bank
        # Bank 1
        self.hall_calls_up: List[int] = []
        self.hall_calls_down: List[int] = []
        # Bank 2
        self.bank2_hall_calls_up: List[int] = []
        self.bank2_hall_calls_down: List[int] = []

        # Pending hall calls — TKE clears the bit ~1 floor before arrival, but
        # the controller is still committed to the stop. Sniffer holds these
        # for up to 10s waiting for door-open. Path builder treats them as
        # soft commitments so ETA at nearby floors doesn't snap shorter then
        # jump back when the door opens.
        self.pending_hall_calls_up: List[int] = []
        self.pending_hall_calls_down: List[int] = []
        self.bank2_pending_hall_calls_up: List[int] = []
        self.bank2_pending_hall_calls_down: List[int] = []

        # Track when hall calls were added (for ETA calculation)
        # Key: (bank, floor, direction)
        self.hall_call_timestamps: Dict[Tuple[int, str], float] = {}
        self.bank2_hall_call_timestamps: Dict[Tuple[int, str], float] = {}

        # Last published predictions (to avoid duplicates)
        self.last_predictions: Dict[Tuple[int, str], Prediction] = {}

        # Track previous service direction for SERVING refinement
        self.prev_service_direction: Dict[int, str] = {1: "none", 2: "none", 3: "none", 4: "none"}

        # Track previous door state for door_opened_at timing
        self.prev_door: Dict[int, str] = {1: "unknown", 2: "unknown", 3: "unknown", 4: "unknown"}

        # Active predictions that can be refined (by bank)
        self.active_predictions: Dict[Tuple[int, str], Prediction] = {}
        self.bank2_active_predictions: Dict[Tuple[int, str], Prediction] = {}

        # Scheduled window predictions: (bank, floor, direction) -> {window: scheduled_time}
        # This tracks when to run predictions at each time window
        self.scheduled_windows: Dict[Tuple[int, int, str], Dict[int, float]] = {}

        # F1 parking queue: ordered list of car_ids in parking order (first parked = first dispatched)
        # Key: bank, Value: list of car_ids in arrival order at F1
        self.parking_queue: Dict[int, List[int]] = {1: [], 2: []}
        # Track previous parking state to detect parking arrivals
        self.prev_is_parking: Dict[int, bool] = {1: False, 2: False, 3: False, 4: False}

        # Per-car active alerts: {car_id: {"type": str, "floor": int, "message": str, "timestamp": float}}
        self.car_alerts: Dict[int, dict] = {}

        # Track previous selections for detecting new stops (for alerts)
        self.prev_selections: Dict[int, set] = {1: set(), 2: set(), 3: set(), 4: set()}

        # Ambient car stickiness: track which car was last selected for each floor/direction
        # Prevents ETA jumping when best-car switches between similar candidates
        # Key: (floor, direction), Value: (car_id, eta)
        self.ambient_car: Dict[Tuple[int, str], Tuple[int, float]] = {}
        self.bank2_ambient_car: Dict[Tuple[int, str], Tuple[int, float]] = {}

        # Track recently served hall calls to debounce re-presses
        # Key: (floor, direction), Value: (car_id, timestamp)
        self.bank1_served_by_car: Dict[Tuple[int, str], Tuple[int, float]] = {}
        self.bank2_served_by_car: Dict[Tuple[int, str], Tuple[int, float]] = {}

        # Per-car passenger tracking for anticipated destinations
        # Tracks passengers from hall call appearance through selection
        self.passenger_trackers: Dict[int, CarPassengerTracker] = {
            1: CarPassengerTracker(1),
            2: CarPassengerTracker(2),
            3: CarPassengerTracker(3),
            4: CarPassengerTracker(4),
        }

    def get_passenger_tracker(self, car_id: int) -> Optional[CarPassengerTracker]:
        """Get the passenger tracker for a car."""
        return self.passenger_trackers.get(car_id)

    def update_elevator(self, car_id: int, status: dict) -> Optional[Tuple[int, str]]:
        """
        Update elevator state from MQTT message.

        Returns (car_id, serving_direction) if a SERVING event was detected,
        otherwise None.
        """
        if car_id not in self.elevators:
            return None

        e = self.elevators[car_id]
        prev_service = self.prev_service_direction.get(car_id, "none")
        new_service = status.get("service_direction") or "none"
        prev_door = self.prev_door.get(car_id, "unknown")
        new_door = status.get("door", "unknown")

        # Update state
        e.floor = status.get("floor")
        e.motion = status.get("motion", "unknown")
        e.direction = status.get("direction")
        e.door = new_door
        e.service_direction = new_service
        e.is_parking = status.get("is_parking", False)
        e.independent_service = status.get("is_independent_service", False)
        e.stop_reason = status.get("stop_reason")  # Why car stopped here (hall_call/selection)
        e.marker_speed = status.get("marker_speed")  # Encoder tape marker speed
        e.current_speed = status.get("current_speed")  # s/floor from sniffer
        e.peak_speed = status.get("peak_speed")  # fastest s/floor this journey from sniffer
        e.display_speed = status.get("display_speed")  # synthetic floors/sec from sniffer
        e.last_update = time.time()

        # Track door open timestamp for ETA adjustment and dwell alerts
        # Don't reset door_opened_at on brief closures (blocked door, leveling, etc.)
        if new_door == "open" and prev_door != "open":
            # Door just opened - check if this is a brief reopen
            door_closed_at = getattr(e, 'door_closed_at', None)
            if door_closed_at and e.door_opened_at:
                # Door was briefly closed - check duration
                close_duration = time.time() - door_closed_at
                if close_duration < 3.0:
                    # Brief closure (< 3s) - keep original door_opened_at for dwell tracking
                    pass
                else:
                    # Long closure - this is a new dwell cycle
                    e.door_opened_at = time.time()
            else:
                # First door open or no prior tracking
                e.door_opened_at = time.time()
            e.door_closed_at = None
        elif new_door != "open" and prev_door == "open":
            # Door just closed - track when it closed
            e.door_closed_at = time.time()
            # EMA-update per-floor dwell from this completed cycle. Skip if
            # we don't have a clean door_opened_at (e.g., predictor restarted
            # mid-dwell). The record_dwell helper drops outliers internally.
            if e.door_opened_at and e.floor is not None:
                dwell = e.door_closed_at - e.door_opened_at
                bank = 1 if car_id <= 3 else 2
                learning.record_dwell(bank, e.floor, dwell, car_id=car_id)
        elif new_door != "open":
            # Door still closed - clear door_opened_at when car starts moving
            # (not on a timer, because Car 4's door byte reports "closed" during
            # the entire dwell period - clearing after 3s loses the dwell info)
            if e.door_opened_at and e.motion == "moving":
                e.door_opened_at = None
                e.door_closed_at = None

        # Track door_opening_at for retry detection
        # When door="opening", record the timestamp. Clear when door reaches "open" or car moves.
        if new_door == "opening" and prev_door != "opening":
            # Door just started opening
            e.door_opening_at = time.time()
        elif new_door == "open":
            # Door reached open state - clear opening timestamp
            e.door_opening_at = None
        elif e.motion == "moving":
            # Car moved away - clear opening timestamp (true abort, not retry)
            e.door_opening_at = None

        # Speed tracking is now centralized in the sniffer/decoder.
        # current_speed, peak_speed, and display_speed are read from MQTT above.

        # Track journey start floor for travel speed calculation
        # Set when car starts moving, clear when car stops
        prev_motion = getattr(self, '_prev_motion', {}).get(car_id, "unknown")
        new_motion = e.motion
        moving_states = ("moving", "brake_release", "slowing")
        stopped_states = ("stopped", "aligning", "door_open", "door_locked", "leveling")

        if new_motion in moving_states and prev_motion not in moving_states:
            # Car just started moving - record journey start floor
            e.journey_start_floor = e.floor
        elif new_motion in moving_states and e.journey_start_floor is None:
            # Car is moving but we don't know journey start (first observation)
            # Use current floor as best approximation
            e.journey_start_floor = e.floor
        elif new_motion in stopped_states and prev_motion not in stopped_states:
            # Car just stopped - clear journey (will reset on next movement)
            e.journey_start_floor = None

            # Clear passengers who have reached their destination
            tracker = self.passenger_trackers.get(car_id)
            if tracker and e.floor is not None:
                # Determine car's direction for clearing passengers
                clear_dir = e.service_direction if e.service_direction in ("up", "down") else e.direction
                if clear_dir:
                    before_count = len(tracker.passengers)
                    tracker.clear_completed_passengers(e.floor, clear_dir)
                    after_count = len(tracker.passengers)
                    if before_count > after_count:
                        print(f"[PASSENGER] Cleared {before_count - after_count} passenger(s) at F{e.floor} on Car{car_id}")

        # Track previous motion for journey detection
        if not hasattr(self, '_prev_motion'):
            self._prev_motion = {}
        self._prev_motion[car_id] = new_motion

        # Track "waiting" state: stopped at non-lobby floor, door closed, no selections
        # Covers both hall call stops (passenger hasn't pressed button) and
        # selection stops (passenger exited, car idle at intermediate floor)
        # Excludes F1 (normal parking/idle location)
        is_waiting = (
            e.motion == "stopped" and
            e.door == "closed" and
            not e.selections and
            e.floor != 1  # Don't alert for F1 idle/parking
        )
        if is_waiting:
            if e.waiting_since is None:
                e.waiting_since = time.time()
            else:
                # Timeout stale stop_reason after 30s of waiting with no input
                # Only for hall call stops - if passenger boarded, they'd press a button within 30s
                # This prevents inflated ETA when nobody actually boarded
                stop_reason = e.stop_reason or {}
                elapsed = time.time() - e.waiting_since
                if elapsed >= 30.0 and stop_reason.get("type") == "hall_call":
                    print(f"[STALE] Car{car_id} stop_reason timeout after {elapsed:.0f}s at F{e.floor} - clearing (nobody boarded?)")
                    e.stop_reason = None
        else:
            e.waiting_since = None

        # Track previous states for next update
        self.prev_service_direction[car_id] = new_service
        self.prev_door[car_id] = new_door

        # Track F1 parking queue for dispatch prediction
        prev_parking = self.prev_is_parking.get(car_id, False)
        new_parking = e.is_parking
        bank = 1 if car_id in [1, 2, 3] else 2

        if new_parking and not prev_parking and e.floor == 1:
            # Car just started parking at F1 - add to end of queue
            if car_id not in self.parking_queue[bank]:
                self.parking_queue[bank].append(car_id)
        elif not new_parking and prev_parking:
            # Car left parking - remove from queue
            if car_id in self.parking_queue[bank]:
                self.parking_queue[bank].remove(car_id)
        elif not new_parking and e.floor != 1:
            # Car moved away from F1 - ensure removed from queue
            if car_id in self.parking_queue[bank]:
                self.parking_queue[bank].remove(car_id)

        self.prev_is_parking[car_id] = new_parking

        # Detect SERVING event: service_direction changed from "none" to "up" or "down"
        # This is used for prediction refinement (handle_serving_refinement)
        # Outcome recording is now handled by sniffer via halls/served topic
        if prev_service == "none" and new_service in ("up", "down"):
            return (car_id, new_service)

        return None

    def update_selections(self, car_id: int, floors: List[int]):
        """Update floor selections for a car, matching new selections to anticipated passengers."""
        if car_id not in self.elevators:
            return

        elevator = self.elevators[car_id]
        old_selections = set(elevator.selections) if elevator.selections else set()
        new_selections = set(floors) if floors else set()

        # Find newly added selections
        added_selections = new_selections - old_selections

        # Try to match each new selection to an anticipated passenger
        tracker = self.passenger_trackers.get(car_id)
        if tracker and added_selections:
            current_floor = elevator.floor
            for selection in added_selections:
                matched = tracker.match_selection(selection, current_floor or 1)
                if matched:
                    print(f"[PASSENGER] Car{car_id} matched selection F{selection} to "
                          f"anticipated passenger from F{matched.pickup_floor} {matched.direction} "
                          f"(was anticipated F{matched.anticipated_dest})")

        elevator.selections = floors

    def update_hall_calls_simple(self, direction: str, floors: List[int]) -> List[Tuple[int, str]]:
        """
        Simple hall call update - just track new calls and update state.
        Outcomes are handled by the halls/served topic from sniffer.

        Returns:
            new_calls: list of (floor, direction) for new calls
        """
        now = time.time()
        new_calls = []

        if direction == "up":
            for floor in floors:
                if floor not in self.hall_calls_up:
                    self.hall_call_timestamps[(floor, "up")] = now
                    new_calls.append((floor, "up"))
            self.hall_calls_up = floors

        elif direction == "down":
            for floor in floors:
                if floor not in self.hall_calls_down:
                    self.hall_call_timestamps[(floor, "down")] = now
                    new_calls.append((floor, "down"))
            self.hall_calls_down = floors

        return new_calls

    def update_bank2_hall_calls_simple(self, direction: str, floors: List[int]) -> List[Tuple[int, str]]:
        """
        Simple Bank 2 hall call update - just track new calls and update state.
        Outcomes are handled by the halls/served topic from sniffer.

        Returns:
            new_calls: list of (floor, direction) for new calls
        """
        now = time.time()
        new_calls = []

        if direction == "up":
            for floor in floors:
                if floor not in self.bank2_hall_calls_up:
                    self.bank2_hall_call_timestamps[(floor, "up")] = now
                    new_calls.append((floor, "up"))
            self.bank2_hall_calls_up = floors

        elif direction == "down":
            for floor in floors:
                if floor not in self.bank2_hall_calls_down:
                    self.bank2_hall_call_timestamps[(floor, "down")] = now
                    new_calls.append((floor, "down"))
            self.bank2_hall_calls_down = floors

        return new_calls

state = PredictorState()

# ML Predictor instance (loads model if available)
ml_predictor = MLPredictor() if ML_AVAILABLE else None


def get_car_states_snapshot(bank: int = 1) -> Dict[int, dict]:
    """Get current car states as a dict for the specified bank."""
    bank_cars = [1, 2, 3] if bank == 1 else [4]
    snapshot = {}
    for car_id in bank_cars:
        elevator = state.elevators.get(car_id)
        if elevator:
            snapshot[car_id] = {
                "floor": elevator.floor,
                "motion": elevator.motion,
                "direction": elevator.direction,
                "service_direction": elevator.service_direction,
                "selections": list(elevator.selections),
                "is_parking": elevator.is_parking,
                "door": elevator.door,
                "journey_start_floor": elevator.journey_start_floor,
                "stop_reason": elevator.stop_reason,
                "current_speed": round(elevator.current_speed, 2) if elevator.current_speed else None,
            }
    return snapshot


# ═══════════════════════════════════════════════════════════════════════════
# Prediction Logic (ported from dispatch_predictor.py - 72% accuracy)
# ═══════════════════════════════════════════════════════════════════════════

def get_stop_duration(floor: int, bank: int = 1, car_id: int = None) -> float:
    """
    Get total stop duration for a floor.

    Uses per-car timing from InfluxDB if available, otherwise falls back to
    phase breakdown or legacy stop_duration_by_floor.
    """
    # If we have per-car timing from InfluxDB, use it
    if car_id is not None and timing_loader.loaded:
        car_timing = timing_loader.get_car_timing(car_id)
        dwell = timing_loader.get_dwell_time_for_car(car_id, floor)
        return (
            car_timing.get("deceleration_time", 5.9) +
            car_timing.get("aligning_time", 1.5) +
            dwell +
            car_timing.get("door_locked_time", 2.5) +
            car_timing.get("acceleration_time", 2.0)
        )

    # Fallback: use learned params phase breakdown
    params = learning.get_params(bank)
    phases = params.get("stop_phases", {})

    if phases:
        per_floor_dwell = params.get("dwell_time_by_floor", {})
        floor_key = str(floor)
        dwell = per_floor_dwell.get(floor_key, phases.get("avg_dwell_time", 8.0))

        return (
            phases.get("deceleration_time", 5.9) +
            phases.get("aligning_time", 1.5) +
            dwell +
            phases.get("door_locked_time", 2.5) +
            phases.get("acceleration_time", 2.0)
        )

    # Legacy fallback
    floor_durations = params.get("stop_duration_by_floor", {})
    if floor in floor_durations:
        return floor_durations[floor]
    return params.get("stop_duration_avg", 16.0)


# ═══════════════════════════════════════════════════════════════════════════
# ETA Calculation — Path-Based Framework
#
# Instead of 5 if/elif reversal checks, we ask ONE question:
#   "Is the call floor on the car's current path?"
#
# Three checks cover ALL scenarios:
#   1. Is the call geographically ahead?     (call_behind if no)
#   2. Does the call direction match travel?  (wrong_direction if no)
#   3. Can the car physically stop in time?   (bypass if no)
#
# If any check fails → reversal. One function finds the furthest point.
# ═══════════════════════════════════════════════════════════════════════════


def reassign_all_predictions(bank: int) -> dict:
    """
    Global optimization: reassign all active predictions to minimize total wait time.

    Uses greedy assignment: repeatedly assign the (call, car) pair with lowest ETA
    until all calls are assigned. This ensures:
    1. Earlier predictions don't unfairly lock cars
    2. New calls can trigger reassignment of older predictions
    3. Total wait time across all calls is minimized

    Returns dict mapping (floor, direction) -> new_car_id for calls that should be reassigned.
    """
    active_preds = state.active_predictions if bank == 1 else state.bank2_active_predictions
    if not active_preds:
        return {}

    bank_cars = [1, 2, 3] if bank == 1 else [4]
    calls = list(active_preds.keys())  # [(floor, direction), ...]

    # Filter out offline/independent cars
    available_cars = []
    for car_id in bank_cars:
        elevator = state.elevators.get(car_id)
        if elevator and elevator.floor is not None:
            if elevator.motion != "offline" and not elevator.independent_service:
                available_cars.append(car_id)

    if not available_cars:
        return {}

    # Greedy assignment algorithm
    assignments = {}  # {(floor, dir): car_id}
    car_commits = {car_id: [] for car_id in available_cars}  # Track assignments per car

    remaining_calls = set(calls)
    assigned_calls = []  # Track all assigned calls to exclude from other cars' paths

    while remaining_calls:
        # Find (call, car) with minimum ETA considering current commits
        best_call, best_car, best_eta = None, None, float('inf')

        for call in remaining_calls:
            floor, direction = call
            for car_id in available_cars:
                elevator = state.elevators.get(car_id)
                if not elevator:
                    continue

                # Calculate ETA with:
                # - committed_calls: what THIS car is committed to
                # - exclude_calls: calls already assigned to OTHER cars
                own_assigned = {(c[0], c[1]) for c in car_commits[car_id]}
                other_cars_calls = [c for c in assigned_calls if c not in own_assigned]
                eta = calculate_eta(elevator, floor, direction, bank,
                                   committed_calls=car_commits[car_id],
                                   exclude_calls=other_cars_calls)
                if eta is not None and eta < best_eta:
                    best_eta = eta
                    best_call = call
                    best_car = car_id

        if best_call is None:
            break  # No valid assignment found for remaining calls

        assignments[best_call] = best_car
        # Add to this car's commits (as 4-tuple with remaining_eta=0, weight=1.0 for fresh)
        commit_tuple = (best_call[0], best_call[1], best_eta, 1.0)
        car_commits[best_car].append(commit_tuple)
        assigned_calls.append((best_call[0], best_call[1]))  # Track for exclusion
        remaining_calls.remove(best_call)

    # Return only calls that need reassignment (different from current)
    reassignments = {}
    for call, new_car in assignments.items():
        current_pred = active_preds.get(call)
        if current_pred and current_pred.predicted_car != new_car:
            reassignments[call] = new_car

    return reassignments


def get_committed_calls_with_remaining_eta(car_id: int, bank: int, exclude_call=None) -> list:
    """
    Get this car's committed calls with their REMAINING ETAs.

    Returns list of (floor, direction, remaining_eta, weight) tuples.

    - remaining_eta: Original ETA minus elapsed time since prediction
    - weight: Trust factor based on prediction age (1.0 fresh, 0.5 stale)

    Uses learning.pending for most up-to-date predictions. This is important
    because during a single run_predictions() cycle, multiple calls' windows
    are processed sequentially. If we only used active_predictions, a call
    processed later in the cycle would see stale data from earlier calls.
    learning.pending always has the latest window prediction for each call.

    IMPORTANT: Only count commitments for hall calls that still exist in the
    actual TKE state. This prevents phantom commitments from inflating ETAs
    when another car serves the call or the call is cancelled.
    """
    now = time.time()
    committed = []

    # Get actual hall calls from TKE state for this bank
    if bank == 1:
        actual_up = set(state.hall_calls_up)
        actual_down = set(state.hall_calls_down)
    else:
        actual_up = set(state.bank2_hall_calls_up)
        actual_down = set(state.bank2_hall_calls_down)

    # Use learning.pending for the most current prediction data
    # This ensures we see the latest window prediction for each call,
    # even if it was just calculated moments ago in the same cycle
    for key, pending_pred in learning.pending.items():
        pred_bank, floor, direction = key
        if pred_bank != bank:
            continue
        if exclude_call and (floor, direction) == exclude_call:
            continue

        # CRITICAL: Verify the hall call still exists in actual TKE state
        # This prevents phantom commitments when another car served the call
        # or the call was cancelled. (Bug fix for 00826B)
        actual_calls = actual_up if direction == "up" else actual_down
        if floor not in actual_calls:
            # Hall call no longer exists - don't count this commitment
            continue

        # Get the latest window prediction for this call
        if not pending_pred.window_predictions:
            continue
        latest_window = max(pending_pred.window_predictions.keys())
        latest = pending_pred.window_predictions[latest_window]

        # Skip if this call isn't assigned to our car
        if latest.predicted_car != car_id:
            continue

        # Calculate remaining ETA from the latest prediction
        # Use the prediction's timestamp for elapsed time calculation
        elapsed = now - pending_pred.timestamp
        remaining_eta = max(0, (latest.predicted_eta or 0) - elapsed)

        # Calculate staleness weight using exponential decay
        # TAU=10s gives: age=0s->1.0, age=5s->0.61, age=10s->0.37, age=15s->0.22
        # DISABLED: Always use weight=1.0 to see raw commitment times
        # TAU = 10.0  # Time constant (seconds)
        # weight = max(0.3, math.exp(-elapsed / TAU))
        weight = 1.0

        committed.append((floor, direction, remaining_eta, weight))

    return committed


def _estimate_passenger_trip_time(floor: int, direction: str,
                                   linear_accel_overhead: float,
                                   linear_speed: float,
                                   dwell_time: float) -> Tuple[float, int, int]:
    """
    Estimate how long a passenger boarding at a floor will travel.

    When a car picks up a hall call passenger, we don't know their destination.
    Estimate based on direction: min(12 floors, distance to terminal).

    Args:
        floor: The floor where passenger boards
        direction: "up" or "down" - which way the passenger wants to go
        linear_accel_overhead: Acceleration overhead from timing model
        linear_speed: Seconds per floor from timing model
        dwell_time: Average dwell time at destination

    Returns:
        (trip_time, estimated_floors, destination_floor):
            - trip_time: Total time for passenger's trip
            - estimated_floors: Number of floors traveled
            - destination_floor: Where car ends up after the trip
    """
    if direction == "up":
        floors_to_terminal = 42 - floor
    else:
        floors_to_terminal = floor - 1

    est_floors = min(12, max(1, floors_to_terminal))
    travel_time = linear_accel_overhead + (est_floors * linear_speed)
    trip_time = travel_time + dwell_time

    # Calculate where car ends up after this trip
    if direction == "up":
        destination_floor = floor + est_floors
    else:
        destination_floor = floor - est_floors

    return trip_time, est_floors, destination_floor


# ═══════════════════════════════════════════════════════════════════════════════
# FULL-PATH ETA CALCULATION
# ═══════════════════════════════════════════════════════════════════════════════
# These functions calculate ETA by building the complete path from current
# position to target floor, summing travel + dwell for each stop.
# Key principle: ETA decreases monotonically, never jumps up unless new stop added.

class PathStop:
    """A stop in the car's path."""
    __slots__ = ('floor', 'stop_type', 'direction', 'passenger_dest')

    def __init__(self, floor: int, stop_type: str, direction: str = None,
                 passenger_dest: int = None):
        self.floor = floor
        self.stop_type = stop_type  # 'selection', 'hall_call', 'passenger_dest'
        self.direction = direction  # For hall calls: 'up' or 'down'
        self.passenger_dest = passenger_dest  # Estimated passenger destination


def get_passenger_dest(car_id: int, pickup_floor: int, direction: str) -> int:
    """
    Get anticipated or actual destination for a passenger from the tracker.

    Looks up the passenger by pickup_floor and direction in the car's tracker.
    If found, returns their actual_dest (if set) or anticipated_dest.
    If not found, falls back to default estimation (DOWN→F1, UP→+12 floors).

    Args:
        car_id: The car's ID
        pickup_floor: Where the passenger boards (hall call floor)
        direction: "up" or "down"

    Returns:
        The passenger's destination floor
    """
    tracker = state.get_passenger_tracker(car_id)
    if tracker:
        # Find matching passenger in tracker
        for p in tracker.passengers:
            if p.pickup_floor == pickup_floor and p.direction == direction:
                # Use actual_dest if set (selection appeared), otherwise anticipated
                dest = p.actual_dest if p.actual_dest is not None else p.anticipated_dest
                return dest

    # Fallback: default estimation when no passenger tracked
    if direction == "down":
        return 1  # DOWN passengers go to lobby
    else:
        return min(pickup_floor + 12, 42)  # UP passengers go ~12 floors up


def build_stop_sequence(elevator: ElevatorState, target_floor: int,
                        target_direction: str, bank: int,
                        committed_calls: list = None,
                        exclude_calls: list = None) -> List[PathStop]:
    """
    Build an ordered sequence of stops from current position to target floor.

    Collects:
    1. Selections (in-cabin passengers) - sorted by travel direction
    2. Hall calls - sorted by travel direction
    3. Committed calls (from active predictions) - treated as virtual hall calls
    4. Estimated passenger destinations for hall calls

    Args:
        committed_calls: List of (floor, direction) tuples this car is committed to serve.
                        These are treated as additional hall calls.

    Returns list of PathStop objects in the order they will be served.
    """
    stops = []

    # Get hall calls for this bank.
    # Union active + pending: pending = TKE cleared the bit but the car is
    # still committed (cleared ~1 floor before arrival). Without this the
    # path drops the stop while the car is still slowing down, then ETAs
    # at nearby floors snap shorter and jump back when the door opens.
    if bank == 1:
        hall_calls_up = set(state.hall_calls_up or []) | set(state.pending_hall_calls_up or [])
        hall_calls_down = set(state.hall_calls_down or []) | set(state.pending_hall_calls_down or [])
    else:
        hall_calls_up = set(state.bank2_hall_calls_up or []) | set(state.bank2_pending_hall_calls_up or [])
        hall_calls_down = set(state.bank2_hall_calls_down or []) | set(state.bank2_pending_hall_calls_down or [])

    # Add committed calls as virtual hall calls
    if committed_calls:
        for commit in committed_calls:
            if len(commit) >= 2:
                c_floor, c_dir = commit[0], commit[1]
                if c_dir == "up":
                    hall_calls_up.add(c_floor)
                elif c_dir == "down":
                    hall_calls_down.add(c_floor)

    # Exclude calls assigned to other cars (used in greedy assignment)
    if exclude_calls:
        for excl in exclude_calls:
            if len(excl) >= 2:
                e_floor, e_dir = excl[0], excl[1]
                if e_dir == "up":
                    hall_calls_up.discard(e_floor)
                elif e_dir == "down":
                    hall_calls_down.discard(e_floor)

    selections = set(elevator.selections or [])
    current_floor = elevator.floor

    # Parking destination — when is_parking is True, the car is committed to
    # one of the designated parking floors. The parking commitment is
    # provisional: TKE re-tasks parking-bound cars to serve calls that
    # appear in the same direction the car is already traveling, before
    # the car reaches the parking floor (decoder.py:677 documents the flip).
    #
    # Rule: include the parking detour ONLY when the target call is in
    # the OPPOSITE direction (the car genuinely parks first, then reverses
    # to serve). When the target is in the same direction as the car's
    # travel toward parking, skip the parking_dest — TKE will re-task,
    # the car never actually parks, and including the detour over-penalises
    # this car for unrelated dispatch.
    parking_dest = None
    if elevator.is_parking and current_floor not in (1, 10, 31):
        candidate_dest = _parking_destination(current_floor)
        target_in_travel_dir = (
            (candidate_dest < current_floor and target_floor < current_floor) or
            (candidate_dest > current_floor and target_floor > current_floor)
        )
        if not target_in_travel_dir:
            parking_dest = candidate_dest

    # Determine initial travel direction
    travel_dir = _effective_travel_direction(elevator)
    if travel_dir is None:
        # Idle car - determine direction based on target
        if target_floor > current_floor:
            travel_dir = "up"
        elif target_floor < current_floor:
            travel_dir = "down"
        else:
            # Already at target - no stops needed
            return []

    # Build path by simulating car movement
    # We'll iterate: serve stops in current direction, then reverse if needed
    visited_floors = set()
    pos = current_floor
    direction = travel_dir
    max_iterations = 100  # Safety limit

    # Check if current floor has a pending stop (selection or hall call)
    # This is checked regardless of motion state - if a call exists at current floor,
    # we need to include it in the path. The main loop only finds stops above/below pos,
    # not at pos itself.
    # NOTE: We always add the stop even if door is open/opening. The stop processing
    # loop skips dwell for stops at starting floor (door handler already counted it).
    if current_floor != target_floor:
        # Check hall calls at current floor first (prefer over selection because
        # hall calls include passenger destination estimation)
        hc_direction = None

        # Check hall calls list - prefer svc_dir if set
        if current_floor in hall_calls_down or current_floor in hall_calls_up:
            check_dir = elevator.service_direction if elevator.service_direction in ("up", "down") else None
            if check_dir == "down" and current_floor in hall_calls_down:
                hc_direction = "down"
            elif check_dir == "up" and current_floor in hall_calls_up:
                hc_direction = "up"
            elif current_floor in hall_calls_down:
                hc_direction = "down"
            elif current_floor in hall_calls_up:
                hc_direction = "up"

        # Fallback: infer from stop_reason or svc_dir if hall call cleared
        if hc_direction is None and not selections:
            hc_direction = _infer_hall_call_direction(elevator)

        if hc_direction is not None:
            passenger_dest = get_passenger_dest(elevator.car_id, current_floor, hc_direction)
            stops.append(PathStop(current_floor, 'hall_call', hc_direction, passenger_dest))
            visited_floors.add(current_floor)
        elif current_floor in selections:
            # Selection only (no hall call at this floor)
            stops.append(PathStop(current_floor, 'selection', None, None))
            visited_floors.add(current_floor)

    # Pre-compute bypass risk (only relevant for moving cars, constant across iterations)
    bypass_risk_floors = _get_bypass_risk_floors(elevator, target_floor) if elevator.motion == "moving" else 0

    for _iter in range(max_iterations):

        # Find next stop in current direction
        next_stop = None
        next_stop_type = None
        next_stop_dir = None

        if direction == "up":
            # Find closest stop above current position
            candidates = []

            # Selections above
            for sel in selections:
                if sel > pos and sel not in visited_floors:
                    # Exclude selection at target floor - when car arrives at target,
                    # selection passenger exits and hall call passengers board in the
                    # SAME door cycle. No extra dwell needed.
                    if sel == target_floor:
                        continue  # Same stop as target, not intermediate
                    candidates.append((sel, 'selection', None))

            # UP hall calls above (same direction - car will serve these)
            # Exclude target floor with matching direction - that's the call we're calculating ETA for
            for hc in hall_calls_up:
                if hc > pos and hc not in visited_floors:
                    if hc == target_floor and target_direction == "up":
                        continue  # This is the target, not an intermediate stop
                    candidates.append((hc, 'hall_call', 'up'))

            # Parking destination above (car is committed to parking — must
            # complete the maneuver before pivoting to serve another call)
            if parking_dest is not None and parking_dest > pos and parking_dest not in visited_floors:
                if not (parking_dest == target_floor and target_direction == "up"):
                    candidates.append((parking_dest, 'parking', None))

            # NOTE: DOWN hall calls are NOT included when going UP
            # A car going UP doesn't stop for DOWN passengers - they wait for
            # a car going DOWN (either another car or this one after reversal)

            if candidates:
                # Pick closest
                candidates.sort(key=lambda x: x[0])
                next_stop, next_stop_type, next_stop_dir = candidates[0]

        else:  # direction == "down"
            # Find closest stop below current position
            candidates = []

            # Selections below
            for sel in selections:
                if sel < pos and sel not in visited_floors:
                    # Exclude selection at target floor - when car arrives at target,
                    # selection passenger exits and hall call passengers board in the
                    # SAME door cycle. No extra dwell needed.
                    if sel == target_floor:
                        continue  # Same stop as target, not intermediate
                    candidates.append((sel, 'selection', None))

            # DOWN hall calls below (same direction - car will serve these)
            # Exclude target floor with matching direction - that's the call we're calculating ETA for
            for hc in hall_calls_down:
                if hc < pos and hc not in visited_floors:
                    if hc == target_floor and target_direction == "down":
                        continue  # This is the target, not an intermediate stop
                    candidates.append((hc, 'hall_call', 'down'))

            # Parking destination below
            if parking_dest is not None and parking_dest < pos and parking_dest not in visited_floors:
                if not (parking_dest == target_floor and target_direction == "down"):
                    candidates.append((parking_dest, 'parking', None))

            # NOTE: UP hall calls are NOT included when going DOWN
            # A car going DOWN doesn't stop for UP passengers - they wait for
            # a car going UP (either another car or this one after reversal)

            if candidates:
                # Pick closest (highest floor when going down)
                candidates.sort(key=lambda x: x[0], reverse=True)
                next_stop, next_stop_type, next_stop_dir = candidates[0]

        if next_stop is None:
            # No more stops in current direction
            # Check if we've reached or passed target WITH matching direction
            # For UP target while going UP: can serve if target is at or above us (we'll reach it)
            # For DOWN target while going DOWN: can serve if target is at or below us

            # IMPORTANT: Don't break if car is AT target floor but DEPARTING from it
            # (motion="moving" means car just left and is no longer available to serve).
            # In this case, we need to find the reversal point and calculate round trip ETA.
            departing_from_target = (pos == target_floor and
                                     pos == elevator.floor and
                                     elevator.motion == "moving")

            # Check bypass risk: if car is moving too fast, it will pass target
            distance_to_target = abs(target_floor - pos)
            can_stop_at_target = distance_to_target > bypass_risk_floors or elevator.motion != "moving"

            if direction == "up" and target_direction == "up" and target_floor >= pos:
                if not departing_from_target and can_stop_at_target:
                    break
            if direction == "down" and target_direction == "down" and target_floor <= pos:
                if not departing_from_target and can_stop_at_target:
                    break

            # Target reachable by continuing in current direction even if target_direction
            # is opposite. E.g., going DOWN from F7 with no more stops, target F1 UP is
            # below — car just continues down to F1. No intermediate stops remain (they
            # would have been found as next_stop), so breaking is safe.
            if direction == "up" and target_floor > pos:
                if not departing_from_target and can_stop_at_target:
                    break
            if direction == "down" and target_floor < pos:
                if not departing_from_target and can_stop_at_target:
                    break

            # Need to reverse - but first, find the TRUE reversal point
            # When going UP, the reversal point is the HIGHEST down hall call (start of DOWN run)
            # When going DOWN, the reversal point is the LOWEST up hall call (start of UP run)
            # Include passenger_dest so ETA accounts for reversal passenger's trip
            if direction == "up":
                # Find highest DOWN call that's above current position
                down_calls_above = [f for f in hall_calls_down if f > pos and f not in visited_floors]
                if down_calls_above:
                    reversal_floor = max(down_calls_above)
                    # Add the reversal point as a stop (it's a DOWN hall call)
                    if reversal_floor != target_floor or target_direction != "down":
                        passenger_dest = get_passenger_dest(elevator.car_id, reversal_floor, 'down')
                        stops.append(PathStop(reversal_floor, 'hall_call', 'down', passenger_dest))
                        visited_floors.add(reversal_floor)
                    pos = reversal_floor
            else:  # direction == "down"
                # Find lowest UP call that's below current position
                up_calls_below = [f for f in hall_calls_up if f < pos and f not in visited_floors]
                if up_calls_below:
                    reversal_floor = min(up_calls_below)
                    # Add the reversal point as a stop (it's an UP hall call)
                    if reversal_floor != target_floor or target_direction != "up":
                        passenger_dest = get_passenger_dest(elevator.car_id, reversal_floor, 'up')
                        stops.append(PathStop(reversal_floor, 'hall_call', 'up', passenger_dest))
                        visited_floors.add(reversal_floor)
                    pos = reversal_floor

            # Track if we found any reversal-point stops
            found_reversal_stops = bool(down_calls_above) if (direction == "up") else bool(up_calls_below)

            # Charge a synthetic reversal cost when a moving car must flip
            # direction without an opposite-direction call to anchor the
            # reversal. Captures the deceleration overshoot + turnaround
            # dwell that the path otherwise misses. Only for cars actually
            # in motion AND only when no intermediate stop has moved pos
            # already — once any stop has been processed (parking, selection,
            # hall call), the car has effectively stopped, so no extra
            # reversal cost is needed for the second leg.
            if (not found_reversal_stops
                    and elevator.motion in ("moving", "slowing")
                    and pos == elevator.floor):
                stops.append(PathStop(pos, 'reversal', None, None))

            # Now reverse direction
            direction = "down" if direction == "up" else "up"

            # Check if target is now reachable in new direction
            # BUT: Only break if there are no unvisited same-direction calls to serve first
            if direction == "up" and target_direction == "up" and target_floor >= pos:
                unvisited_up = [f for f in hall_calls_up if f > pos and f < target_floor and f not in visited_floors]
                if not unvisited_up:
                    break
            if direction == "down" and target_direction == "down" and target_floor <= pos:
                unvisited_down = [f for f in hall_calls_down if f < pos and f > target_floor and f not in visited_floors]
                if not unvisited_down:
                    break

            # If we found reversal-point stops, continue to find more stops in new direction
            if found_reversal_stops:
                continue

            # No reversal-point stops found - check if target is reachable via final travel
            # E.g., at F7 going DOWN with target F1 UP - we'll reach F1 going DOWN,
            # then reverse to UP and serve F1 UP. Final travel handles this.
            # BUT: Only break if there are no unvisited calls in the new direction to serve first!
            if direction == "down" and target_direction == "up" and target_floor < pos:
                # Check for unvisited DOWN calls below that must be served first
                unvisited_down_below = [f for f in hall_calls_down if f < pos and f not in visited_floors]
                if not unvisited_down_below:
                    break  # Will travel DOWN to target, then reverse to serve UP
            if direction == "up" and target_direction == "down" and target_floor > pos:
                # Check for unvisited UP calls above that must be served first
                unvisited_up_above = [f for f in hall_calls_up if f > pos and f not in visited_floors]
                if not unvisited_up_above:
                    break  # Will travel UP to target, then reverse to serve DOWN

            # Continue looking for stops in new direction
            continue

        # Check if target is reached before this stop
        # IMPORTANT: Only break if target DIRECTION matches current travel direction
        # Example: F7 UP target while going DOWN - car passes F7 but can't serve UP
        #          Must continue to reversal point, then come back UP
        #
        # Check bypass risk: if car is moving too fast, it will pass target
        distance_to_target = abs(target_floor - pos)
        can_stop_at_target = distance_to_target > bypass_risk_floors or elevator.motion != "moving"

        if direction == "up" and target_direction == "up":
            if target_floor <= next_stop and target_floor > pos and can_stop_at_target:
                # Target UP is on the way while going UP, and car can stop there
                break
        if direction == "down" and target_direction == "down":
            if target_floor >= next_stop and target_floor < pos and can_stop_at_target:
                # Target DOWN is on the way while going DOWN, and car can stop there
                break

        # Add this stop
        visited_floors.add(next_stop)

        if next_stop_type == 'hall_call':
            passenger_dest = get_passenger_dest(elevator.car_id, next_stop, next_stop_dir)
            stops.append(PathStop(next_stop, next_stop_type, next_stop_dir, passenger_dest))
        else:
            stops.append(PathStop(next_stop, next_stop_type, next_stop_dir, None))

        pos = next_stop

    return stops


def calculate_full_path_eta(elevator: ElevatorState, target_floor: int,
                            target_direction: str, bank: int,
                            committed_calls: list = None,
                            exclude_calls: list = None,
                            return_breakdown: bool = False) -> float:
    """
    Calculate ETA using full-path approach.

    1. Build ordered list of stops from current position to target
    2. Sum travel + dwell for each stop
    3. Account for current state (remaining dwell if at a stop)

    Args:
        committed_calls: List of (floor, direction) tuples this car is committed to serve.
        return_breakdown: If True, return (eta, breakdown_dict) tuple.

    Returns ETA in seconds (or tuple if return_breakdown=True).
    """
    if elevator.floor is None:
        return 999.0

    # Get timing parameters
    params = learning.get_params(bank)
    car_timing = timing_loader.get_car_timing(elevator.car_id)

    linear_params = timing_loader.get_linear_travel_params(elevator.car_id)
    linear_speed = linear_params.get("linear_speed", 0.894)
    accel_overhead = linear_params.get("accel_overhead", 2.88)

    avg_dwell = car_timing.get("avg_dwell_time",
                               params.get("stop_phases", {}).get("avg_dwell_time", 8.0))
    door_close_time = car_timing.get("door_locked_time",
                                     params.get("stop_phases", {}).get("door_locked_time", 2.5))
    door_open_time = car_timing.get("aligning_time",
                                    params.get("stop_phases", {}).get("aligning_time", 1.5))

    # Check if car is already at target floor and can serve
    if elevator.floor == target_floor:
        svc_dir = elevator.service_direction
        svc_matches = svc_dir == target_direction or svc_dir in (None, "none")

        # Check if opposite svc_dir is stale (transition gap, 0A47BD).
        # When car has no selections and no visible hall calls in svc_dir direction,
        # svc_dir is lingering from previous run and will flip in 1-2s.
        if not svc_matches and svc_dir in ("up", "down") and not elevator.selections:
            if bank == 1:
                calls_in_svc = state.hall_calls_up if svc_dir == "up" else state.hall_calls_down
            else:
                calls_in_svc = state.bank2_hall_calls_up if svc_dir == "up" else state.bank2_hall_calls_down
            # Also check stop_reason — if car is actively serving a hall call
            # in the svc_dir direction, svc_dir is NOT stale even if the hall call
            # cleared (passenger boarded but not yet delivered). (050EE3)
            stop_reason = elevator.stop_reason
            has_active_stop = (
                stop_reason and
                stop_reason.get("type") == "hall_call" and
                stop_reason.get("direction") == svc_dir
            )
            if not calls_in_svc and not has_active_stop:
                svc_matches = True  # svc_dir is stale, treat as matching

        # Include "slowing" - car is about to stop at target floor
        is_stopping = elevator.motion in ("stopped", "aligning", "door_locked", "leveling", "slowing")

        # Check for selections that would take car away before serving target
        # e.g., car at F3 with selection [1] must go DOWN first before serving F3 UP
        selections = elevator.selections or []
        if target_direction == "up":
            has_conflicting_selections = any(s < target_floor for s in selections)
        else:  # down
            has_conflicting_selections = any(s > target_floor for s in selections)

        is_departing_with_passengers, _ = _is_departing(elevator)

        if is_stopping and svc_matches and not has_conflicting_selections and not is_departing_with_passengers:
            # Car is here and can serve - minimal ETA
            if elevator.door == "open":
                eta = 0.0
            elif elevator.door == "opening":
                eta = door_open_time * 0.5
            elif elevator.motion == "slowing":
                # Still decelerating - add time for leveling + door open
                eta = 2.0 + door_open_time  # ~2s to finish stopping
            else:
                eta = door_open_time

            if return_breakdown:
                return (eta, {"at_target": True, "reason": "car at target floor"})
            return eta

    # Build the stop sequence (includes committed calls as virtual hall calls,
    # excludes calls assigned to other cars)
    stops = build_stop_sequence(elevator, target_floor, target_direction, bank,
                                committed_calls=committed_calls,
                                exclude_calls=exclude_calls)

    # Calculate total ETA while tracking detailed breakdown
    total_eta = 0.0
    current_pos = elevator.floor

    # Breakdown tracking
    door_time = 0.0
    door_detail = None
    travel_time = 0.0
    travel_floors = 0
    stops_detail = []
    arrival_time = door_open_time

    # Handle current state - if car is dwelling at current floor
    # Check motion state FIRST when it indicates door phase (door_locked/aligning)
    # because motion updates faster than door byte during transitions
    if elevator.motion == "door_locked":
        # Motion says door is locked - dwell is complete, departure imminent
        # This takes priority over door=="open" which may lag during transition
        if elevator.floor != target_floor:
            door_time = door_close_time * 0.5
            total_eta += door_time
            door_detail = {
                "time": door_time,
                "door_state": "motion_door_locked",
                "close_time": door_time,
                "reason": f"door closing (motion) at F{elevator.floor}"
            }

    elif elevator.door == "open":
        # Door is open - use remaining dwell calculation
        if elevator.door_opened_at:
            elapsed = time.time() - elevator.door_opened_at
            remaining_dwell = max(0, avg_dwell - elapsed)
        else:
            remaining_dwell = avg_dwell

        # Only count dwell if this isn't the target floor
        # (build_stop_sequence skips current floor when door is open, so no double-count)
        if elevator.floor != target_floor:
            door_time = remaining_dwell + door_close_time
            total_eta += door_time
            door_detail = {
                "time": door_time,
                "door_state": "open",
                "remaining_dwell": round(remaining_dwell, 1),
                "close_time": door_close_time,
                "reason": f"completing dwell at F{elevator.floor}"
            }

    elif elevator.door == "closing":
        # Door is closing - check if this is a retry sequence
        if elevator.floor != target_floor:
            # Check for retry: door_opening_at set means door started opening but never reached "open"
            if elevator.door_opening_at:
                elapsed_since_opening = time.time() - elevator.door_opening_at
                if elapsed_since_opening < 3.0:
                    # Retry sequence - door is closing but will reopen
                    # Use same logic as door="closed" retry
                    full_cycle = door_open_time + avg_dwell + door_close_time
                    remaining = max(door_close_time, full_cycle - elapsed_since_opening)
                    door_time = remaining
                    total_eta += door_time
                    door_detail = {
                        "time": door_time,
                        "door_state": "closing_retry",
                        "elapsed_since_opening": round(elapsed_since_opening, 1),
                        "remaining": round(remaining, 1),
                        "reason": f"door closing (retry) at F{elevator.floor} (opened {elapsed_since_opening:.1f}s ago)"
                    }
                else:
                    # Normal close - just add remaining close time
                    door_time = door_close_time * 0.5
                    total_eta += door_time
                    door_detail = {
                        "time": door_time,
                        "door_state": "closing",
                        "close_time": door_time,
                        "reason": f"door closing at F{elevator.floor}"
                    }
            elif elevator.door_opened_at and (time.time() - elevator.door_opened_at) < 3.0:
                # Car 4 pattern: door briefly reached "open" (clearing door_opening_at)
                # then immediately started closing. Use door_opened_at for remaining dwell.
                elapsed = time.time() - elevator.door_opened_at
                full_cycle = avg_dwell + door_close_time
                remaining = max(door_close_time, full_cycle - elapsed)
                door_time = remaining
                total_eta += door_time
                door_detail = {
                    "time": door_time,
                    "door_state": "closing_car4_dwell",
                    "elapsed": round(elapsed, 1),
                    "remaining": round(remaining, 1),
                    "reason": f"door closing (Car 4 dwell) at F{elevator.floor} (opened {elapsed:.1f}s ago)"
                }
            else:
                # Normal close - just add remaining close time
                door_time = door_close_time * 0.5
                total_eta += door_time
                door_detail = {
                    "time": door_time,
                    "door_state": "closing",
                    "close_time": door_time,
                    "reason": f"door closing at F{elevator.floor}"
                }

    elif elevator.door == "opening":
        # Door is opening - add remaining open time + full dwell + close
        # (build_stop_sequence skips current floor when door is opening, so no double-count)
        if elevator.floor != target_floor:
            remaining_open = door_open_time * 0.5
            door_time = remaining_open + avg_dwell + door_close_time
            total_eta += door_time
            door_detail = {
                "time": door_time,
                "door_state": "opening",
                "remaining_open": round(remaining_open, 1),
                "dwell_time": round(avg_dwell, 1),
                "close_time": door_close_time,
                "reason": f"door opening at F{elevator.floor}"
            }

    elif elevator.door == "closed" and elevator.floor != target_floor and (
            elevator.door_opening_at or elevator.door_opened_at):
        # Door is "closed" but we know it recently opened. Two paths:
        # A) door_opening_at set: door started opening but never reached "open" (retry sequence)
        # B) door_opened_at set: door briefly reached "open" then went back to "closed"
        #    (Car 4 protocol: door byte reports "closed" during entire dwell period)
        # Both cases: estimate remaining dwell from the timestamp.
        if elevator.door_opening_at:
            dwell_start = elevator.door_opening_at
            extra_open_time = door_open_time  # Still need to finish opening
        else:
            dwell_start = elevator.door_opened_at
            extra_open_time = 0  # Already opened
        elapsed = time.time() - dwell_start
        full_cycle = extra_open_time + avg_dwell + door_close_time
        if elapsed < full_cycle:
            remaining = max(door_close_time, full_cycle - elapsed)
            door_time = remaining
            total_eta += door_time
            door_detail = {
                "time": door_time,
                "door_state": "dwell_from_opening",
                "elapsed": round(elapsed, 1),
                "remaining": round(remaining, 1),
                "reason": f"dwelling at F{elevator.floor} (opened {elapsed:.1f}s ago)"
            }
        else:
            # Dwell timer expired but car is still here — it should depart any moment.
            # Set door_detail to 0 so the stop loop defers (doesn't re-add full dwell).
            door_detail = {
                "time": 0,
                "door_state": "dwell_expired",
                "elapsed": round(elapsed, 1),
                "remaining": 0,
                "reason": f"dwell expired at F{elevator.floor} ({elapsed:.1f}s ago)"
            }

    # For slowing/stopped with door closed: door_detail is None, so the stop loop
    # will count full dwell at the starting floor. When the door opens, door_detail
    # gets set and the stop loop defers to the door handler's remaining dwell.

    # Process each stop in sequence
    for stop_idx, stop in enumerate(stops):
        stop_info = {
            "floor": stop.floor,
            "type": stop.stop_type,
            "direction": stop.direction,
        }

        # Travel to this stop
        floors = abs(stop.floor - current_pos)
        if floors > 0:
            seg_travel = accel_overhead + (floors * linear_speed)
            total_eta += seg_travel
            travel_time += seg_travel
            travel_floors += floors
            stop_info["travel_to"] = round(seg_travel, 1)
            stop_info["travel_floors"] = floors

        # Dwell at this stop (full dwell + door close)
        # Skip dwell at starting floor ONLY when door handler already counted remaining dwell.
        # When door is still closed (slowing/stopped), door handler adds nothing, so we must
        # count full dwell here to avoid a +15s jump when the door finally opens.
        if stop.floor == elevator.floor and door_detail is not None:
            stop_info["dwell"] = 0
            stop_info["door_close"] = 0
            stop_info["stop_time"] = 0
            stop_info["at_start"] = True  # Debug marker
        else:
            stop_dwell = avg_dwell + door_close_time
            total_eta += stop_dwell
            stop_info["dwell"] = round(avg_dwell, 1)
            stop_info["door_close"] = round(door_close_time, 1)
            stop_info["stop_time"] = round(stop_dwell, 1)

        # If this is a hall call or anticipated hall call, account for passenger trip
        # BUT: use batched passenger model - elevator picks up all same-direction passengers
        # and delivers them in order. Don't move current_pos to passenger_dest.
        if stop.stop_type == 'hall_call' and stop.passenger_dest is not None:
            passenger_floors = abs(stop.passenger_dest - stop.floor)
            stop_info["passenger_dest"] = stop.passenger_dest

            # Check if passenger destination is on the travel path
            # Dest is "on path" if elevator will pass through it to reach:
            #   1. The target floor (original check), OR
            #   2. Any remaining stop in the sequence (new check)
            # If on path, only add DWELL (marginal cost), not TRAVEL
            dest_on_path = False
            dest_on_path_to_stop = False  # On path to intermediate stop (not target)

            # Check 0: Target is between pickup and passenger dest
            # When passenger goes FURTHER than target in travel direction,
            # the car passes through target first — passenger trip is irrelevant
            # to this ETA (it all happens after reaching target).
            # E.g., car at F25 going DOWN, target F3, passenger_dest F1:
            #   car passes F3 on the way to F1, so ETA to F3 = direct travel only.
            target_before_dest = False
            if stop.direction == "down" and stop.passenger_dest < target_floor <= stop.floor:
                target_before_dest = True
            elif stop.direction == "up" and stop.passenger_dest > target_floor >= stop.floor:
                target_before_dest = True

            # Check 1: On path to target
            if stop.direction == "down" and stop.passenger_dest <= stop.floor and stop.passenger_dest >= target_floor:
                # DOWN passenger going to a floor at or above target (on the way down)
                dest_on_path = True
            elif stop.direction == "up" and stop.passenger_dest >= stop.floor and stop.passenger_dest <= target_floor:
                # UP passenger going to a floor at or below target (on the way up)
                dest_on_path = True

            # Check 2: On path to any remaining stop in same direction
            # E.g., F7 UP passenger going to F19 when we have stops at F20, F32
            # F19 is between F7 and F20, so travel is already covered
            if not dest_on_path:
                remaining_stops = stops[stop_idx + 1:]
                if stop.direction == "up":
                    # Find max floor among remaining stops (furthest UP point)
                    remaining_floors = [s.floor for s in remaining_stops]
                    if remaining_floors:
                        max_floor = max(remaining_floors)
                        # If dest is between pickup and max_floor, travel is covered
                        if stop.passenger_dest >= stop.floor and stop.passenger_dest <= max_floor:
                            dest_on_path_to_stop = True
                elif stop.direction == "down":
                    # Find min floor among remaining stops (furthest DOWN point)
                    remaining_floors = [s.floor for s in remaining_stops]
                    if remaining_floors:
                        min_floor = min(remaining_floors)
                        # If dest is between pickup and min_floor, travel is covered
                        if stop.passenger_dest <= stop.floor and stop.passenger_dest >= min_floor:
                            dest_on_path_to_stop = True

            if target_before_dest:
                # Car reaches target before delivering passenger - skip all passenger costs
                stop_info["passenger_after_target"] = True
            elif not dest_on_path and not dest_on_path_to_stop and passenger_floors > 0:
                # Passenger destination requires detour - add full trip time
                passenger_travel = accel_overhead + (passenger_floors * linear_speed)
                total_eta += passenger_travel
                travel_time += passenger_travel
                travel_floors += passenger_floors
                stop_info["passenger_travel"] = round(passenger_travel, 1)
                stop_info["passenger_floors"] = passenger_floors

                # Dwell at passenger's destination (skip if it's the target floor)
                if stop.passenger_dest != target_floor:
                    dest_dwell = avg_dwell + door_close_time
                    total_eta += dest_dwell
                    stop_info["passenger_dest_dwell"] = round(dest_dwell, 1)
            elif dest_on_path:
                stop_info["passenger_on_path"] = True
                # Still add destination dwell — even "on path" passengers stop somewhere,
                # and the default F1 estimate may be wrong (passenger might stop at F3, etc.)
                dest_dwell = avg_dwell + door_close_time
                total_eta += dest_dwell
                stop_info["passenger_dest_dwell"] = round(dest_dwell, 1)
            elif dest_on_path_to_stop:
                # Passenger dest is on path to intermediate stop - only add dwell (marginal cost)
                stop_info["passenger_on_path_to_stop"] = True
                if stop.passenger_dest != target_floor:
                    dest_dwell = avg_dwell + door_close_time
                    total_eta += dest_dwell
                    stop_info["passenger_dest_dwell"] = round(dest_dwell, 1)
                    stop_info["passenger_marginal_cost"] = True

        # Elevator position follows stop sequence, not passenger destinations
        # (batched model: pick up multiple passengers, deliver in order)
        current_pos = stop.floor

        stops_detail.append(stop_info)

    # Final travel to target floor
    final_floors = abs(target_floor - current_pos)
    final_travel = 0.0
    if final_floors > 0:
        final_travel = accel_overhead + (final_floors * linear_speed)
        total_eta += final_travel
        travel_time += final_travel
        travel_floors += final_floors

    # Add door open time at target
    total_eta += arrival_time

    if return_breakdown:
        # Format stop details for UI (expects 'detail' not 'details', and specific fields)
        ui_stops_detail = []
        for sd in stops_detail:
            ui_stop = {
                "floor": sd["floor"],
                "type": sd["type"],
                "time": sd.get("stop_time", 0) + sd.get("travel_to", 0),  # Total time for this stop
                "travel_to": sd.get("travel_to", 0),
                "dwell": sd.get("dwell", avg_dwell),
                "door_open": door_open_time,
                "door_close": sd.get("door_close", door_close_time),
            }
            # Add passenger trip info if present
            if "passenger_dest" in sd:
                ui_stop["passenger_dest"] = sd["passenger_dest"]
                ui_stop["passenger_travel"] = sd.get("passenger_travel", 0)
                ui_stop["passenger_floors"] = sd.get("passenger_floors", 0)
            if "passenger_dest_dwell" in sd:
                ui_stop["passenger_dest_dwell"] = sd["passenger_dest_dwell"]
            if sd.get("passenger_on_path"):
                ui_stop["passenger_on_path"] = True
            if sd.get("passenger_marginal_cost"):
                ui_stop["passenger_marginal_cost"] = True
            ui_stops_detail.append(ui_stop)

        breakdown = {
            "from_floor": elevator.floor,
            "to_floor": target_floor,
            "direction": target_direction,
            "car_id": elevator.car_id,
            "car_direction": elevator.direction or "none",
            "distance": abs(elevator.floor - target_floor),
            "method": "full_path",
            "travel_time_per_floor": linear_speed,
            "total": round(total_eta, 1),
            # Detailed timing components (matching UI field names)
            "door": door_detail,
            "travel": {
                "time": round(travel_time, 1),
                "floors": travel_floors,
                "speed_per_floor": linear_speed,
                "distance_bucket": f"{travel_floors}fl",
            },
            "stops": {
                "total_stops": len(stops),
                "detail": ui_stops_detail,  # UI expects 'detail' not 'details'
            },
            "arrival": {
                "time": round(arrival_time, 1),
                "deceleration": 0,  # Already at target, no decel
                "door_open": door_open_time,
                "reason": f"door open at F{target_floor}"
            },
        }
        return (total_eta, breakdown)

    return total_eta


def _parking_destination(current_floor: int) -> int:
    """Building's designated parking floor for a car at `current_floor`.

    Parking zones (observed at the single test installation):
      - F1 lobby covers floors 1–5
      - F10 mid covers floors 6–20
      - F31 high covers floors 21–42
    Building-specific; if reused on another deployment this needs to move
    into config.
    """
    if current_floor <= 5:
        return 1
    if current_floor <= 20:
        return 10
    return 31


def _effective_travel_direction(elevator: ElevatorState) -> Optional[str]:
    """What direction is the car effectively committed to travel?

    Returns "up", "down", or None (idle — can go anywhere).
    """
    # Actively moving: use actual direction
    if elevator.motion in ("moving", "slowing", "leveling", "aligning", "brake_release", "pre_depart") and elevator.direction in ("up", "down"):
        return elevator.direction

    # Infer from stop_reason or svc_dir when door open and no selections
    hall_dir = _infer_hall_call_direction(elevator)
    if hall_dir:
        return hall_dir

    # If car has service_direction, check if it's actually serving something
    # svc_dir can linger after completing a call - only trust it if:
    # - Car is moving/slowing (actively traveling), OR
    # - Car has selections (passengers to deliver)
    svc = elevator.service_direction
    if svc and svc not in ("none", None):
        is_moving = elevator.motion in ("moving", "slowing")
        has_selections = bool(elevator.selections)

        if is_moving or has_selections:
            return svc
        # Otherwise svc_dir is stale - car is idle, fall through

    # Has selections but no explicit direction — infer from selections
    if elevator.selections:
        above = any(s > elevator.floor for s in elevator.selections)
        below = any(s < elevator.floor for s in elevator.selections)
        if above and not below:
            return "up"
        if below and not above:
            return "down"
        # Selections on both sides: pick direction of closest
        if above and below:
            closest_up = min(s for s in elevator.selections if s > elevator.floor)
            closest_down = max(s for s in elevator.selections if s < elevator.floor)
            return "up" if (closest_up - elevator.floor) <= (elevator.floor - closest_down) else "down"

    return None


def _get_bypass_risk_floors(elevator: ElevatorState, call_floor: int = None) -> int:
    """Calculate bypass risk floors based on measured speed.

    Returns the number of floors within which a moving car cannot stop.
    Based on current_speed (seconds per floor):
      - < 1.0 s/floor → 5 floors (full cruising speed)
      - 1.0-1.3 s/floor → 4 floors (medium, accelerating/decelerating)
      - > 1.3 s/floor → 0 floors (slow, floor-to-floor - can stop anywhere)
      - No measurement → 0 floors (don't assume bypass without speed data)

    Terminal floors (F1, F42) always return 0 — cars physically cannot
    pass terminal floors, so bypass risk never applies there.
    """
    # Terminal floors: cars must stop at physical limits
    if call_floor is not None and call_floor in (1, 42):
        return 0

    if elevator.current_speed is None:
        # No speed measurement - don't assume bypass risk
        return 0

    speed = elevator.current_speed
    if speed < 1.0:
        return 5  # Full cruising speed
    elif speed <= 1.3:
        return 4  # Medium speed
    else:
        return 0  # Slow (floor-to-floor) - can stop anywhere


def _get_deceleration_distance(elevator: ElevatorState) -> int:
    """Calculate deceleration distance based on travel speed before slowing.

    Returns the number of floors before a stop where the car starts slowing.
    Uses peak_speed (speed before deceleration started) when available,
    otherwise uses conservative defaults.

    Based on peak_speed (seconds per floor):
      - < 1.0 s/floor → 3 floors (full cruising speed)
      - 1.0-1.5 s/floor → 2 floors (medium speed)
      - > 1.5 s/floor → 1 floor (slow speed)
      - No measurement → conservative default
    """
    # Use peak_speed if available (speed before slowing started)
    # Otherwise fall back to current_speed, then conservative default
    speed = getattr(elevator, 'peak_speed', None) or elevator.current_speed

    if speed is None:
        # No speed measurement - use conservative default
        # Assume fast travel if slowing (that's when bypass matters)
        return 3 if elevator.motion == "slowing" else 1

    if speed < 1.0:
        return 3  # Full cruising speed - starts slowing 3 floors out
    elif speed <= 1.5:
        return 2  # Medium speed
    else:
        return 1  # Slow speed - minimal deceleration needed


def _is_slowing_for_selection(elevator: ElevatorState, call_floor: int, travel_dir: str) -> bool:
    """Check if a slowing car is stopping for a selection, not a hall call.

    When a car is slowing and has a selection within deceleration distance,
    it's likely stopping for that selection and will bypass intermediate hall calls.

    Returns True if car will bypass call_floor to reach its selection.
    """
    if elevator.motion != "slowing":
        return False

    if not elevator.selections:
        return False

    decel_distance = _get_deceleration_distance(elevator)

    # Find selections in the travel direction within deceleration distance
    for sel in elevator.selections:
        if travel_dir == "down" and sel < elevator.floor:
            # Selection is below car (in travel direction)
            distance_to_sel = elevator.floor - sel
            if distance_to_sel <= decel_distance:
                # Car is slowing for this selection
                # Check if call_floor is between car and selection (would be bypassed)
                if sel < call_floor < elevator.floor:
                    return True
        elif travel_dir == "up" and sel > elevator.floor:
            # Selection is above car (in travel direction)
            distance_to_sel = sel - elevator.floor
            if distance_to_sel <= decel_distance:
                # Car is slowing for this selection
                # Check if call_floor is between car and selection (would be bypassed)
                if elevator.floor < call_floor < sel:
                    return True

    return False


def _is_stop_before_target(elevator: ElevatorState, stop_floor: int,
                           target_floor: int, target_dir: str) -> bool:
    """Check if a stop floor is between the car and the target (adds delay).

    Returns True if the stop_floor would be reached BEFORE target_floor,
    meaning it adds delay to the ETA.
    """
    if elevator.floor is None:
        return False

    car_floor = elevator.floor

    # Determine travel direction
    if target_floor > car_floor:
        # Going UP to target
        # Stop adds delay if it's between car and target (exclusive of target)
        return car_floor < stop_floor < target_floor
    elif target_floor < car_floor:
        # Going DOWN to target
        # Stop adds delay if it's between car and target (exclusive of target)
        return target_floor < stop_floor < car_floor
    else:
        # Already at target floor - no intermediate stops possible
        return False


def _is_call_on_path(elevator: ElevatorState, call_floor: int, call_direction: str,
                     travel_dir: Optional[str], bypass_risk_floors: int = None,
                     hall_calls_up: list = None, hall_calls_down: list = None) -> Tuple[bool, str]:
    """Can the car serve this call without reversing?

    Returns (on_path, reason_code).
    Reason codes: "at_floor", "idle", "direct", "call_behind",
                  "wrong_direction", "bypass", "bypass_exempt"
    """
    # Car is idle (no direction commitment) - can serve any call
    if travel_dir is None:
        return True, "at_floor" if elevator.floor == call_floor else "idle"

    # Car is at call floor - check if it can serve or is leaving
    if elevator.floor == call_floor:
        # If car is actively moving, it's leaving the floor and can't serve
        # (Must reverse back after completing current trip)
        if elevator.motion == "moving":
            return False, "call_behind"  # Car just left, call is now behind

        # IMPORTANT: Check for selections AHEAD in travel direction
        # Even if car is at call floor, if it has selections ahead, it must serve them first
        # Example: Car at F7 going UP with selection [8], call F7 DOWN
        #   - Car must go to F8 first, then reverse back to F7
        has_selections_ahead = False
        if travel_dir == "up":
            has_selections_ahead = any(s > elevator.floor for s in elevator.selections)
        elif travel_dir == "down":
            has_selections_ahead = any(s < elevator.floor for s in elevator.selections)

        if has_selections_ahead:
            # If call direction matches travel, car can serve call on the way to selections
            # Example: Car at F24 going DOWN with sel=[1], call F24 DOWN
            #   - Car stops at F24, picks up DOWN passengers, continues to F1 ✓
            if call_direction == travel_dir:
                return True, "at_floor"
            # Call direction doesn't match - car must serve selections first, then come back
            return False, "wrong_direction"

        # If car is committed to same direction as call, it can serve immediately
        if travel_dir == call_direction:
            return True, "at_floor"

        # IMPORTANT: If service_direction matches call direction, car is serving THIS call
        # even if travel direction (from motion) doesn't match. This happens when car
        # arrives from opposite direction (e.g., came DOWN to serve UP call).
        # Example: Car at F4 slowing with direction=down, service_direction=up, call=F4 UP
        #   - travel_dir=down (from motion), but service_direction=up means serving this call
        if elevator.service_direction == call_direction:
            return True, "at_floor"

        # SPECIAL CASE: Car at call floor with ONLY a selection at this floor
        # Once the selection is served (door opens, passenger exits), car becomes idle
        # and can serve the hall call in any direction.
        # Example: Car at F1 going DOWN with sel=[1], call F1 UP
        #   - Car stops at F1 for selection, doors open, passenger exits
        #   - No more selections, car is idle, F1 UP passengers can board ✓
        selections = elevator.selections or []
        if call_floor in selections and len(selections) == 1:
            return True, "selection_at_call"

        # Car is committed to opposite direction - must complete that first
        # (e.g., car at F10 committed UP, call at F10 DOWN - can't serve immediately)
        return False, "wrong_direction"

    # Check 1: Is the call floor geographically ahead of the car?
    going_up = (travel_dir == "up")
    call_ahead = (going_up and call_floor > elevator.floor) or \
                 (not going_up and call_floor < elevator.floor)

    if not call_ahead:
        return False, "call_behind"

    # Check 2: Will the car be going the right direction at the call floor?
    if call_direction != travel_dir:
        # SPECIAL CASE: Car has ONLY a selection AT the call floor (no other selections)
        # Car will stop there, doors open, and can change direction to serve hall call
        # Example: Car at F4 going DOWN with sel=[3], call F3 UP
        #   - Car stops at F3 for selection, doors open, no more selections
        #   - Car can change to UP direction, F3 UP passengers board ✓
        # BUT: If car has OTHER selections, it will continue in same direction:
        #   - Car at F4 going DOWN with sel=[3, 1], call F3 UP
        #   - Car stops at F3, doors open, but must continue DOWN to F1
        #   - F3 UP passengers cannot board (car going DOWN) ✗
        selections = elevator.selections or []
        if call_floor in selections and len(selections) == 1:
            # Only one selection and it's at call floor - car can change direction
            # Check if call_floor is ahead in travel direction
            if travel_dir == "up" and call_floor > elevator.floor:
                return True, "selection_at_call"
            elif travel_dir == "down" and call_floor < elevator.floor:
                return True, "selection_at_call"
        return False, "wrong_direction"

    # Check 3: Bypass risk — too close to stop (for moving cars)
    if elevator.motion == "moving":
        # Calculate bypass risk dynamically based on measured speed
        effective_bypass_floors = bypass_risk_floors if bypass_risk_floors is not None else _get_bypass_risk_floors(elevator, call_floor)
        distance = abs(elevator.floor - call_floor)
        if 0 < distance <= effective_bypass_floors:
            return False, "bypass"

    # Check 4: Slowing for selection — car is decelerating toward a selection, not hall call
    # If car is slowing and has a selection within deceleration distance,
    # it will bypass intermediate hall calls to reach that selection
    if _is_slowing_for_selection(elevator, call_floor, travel_dir):
        return False, "slowing_for_selection"

    return True, "direct"


def _find_furthest_and_stops(elevator: ElevatorState, travel_dir: str,
                             hall_calls_up: list, hall_calls_down: list,
                             bypass_overshoot: int = 0) -> Tuple[int, List[int]]:
    """Find the furthest point the car must reach before reversing, plus stops along the way.

    ONE function replaces 5 duplicated find-furthest blocks.
    """
    furthest = elevator.floor
    stops = []
    going_up = (travel_dir == "up")

    # If car is heading to parking, use parking destination as furthest point
    if elevator.is_parking:
        parking_dest = _parking_destination(elevator.floor)
        # Only use parking dest if it's in the travel direction
        if going_up and parking_dest > elevator.floor:
            furthest = parking_dest
        elif not going_up and parking_dest < elevator.floor:
            furthest = parking_dest

    # Selections in travel direction
    for sel in elevator.selections:
        if going_up and sel > elevator.floor:
            if sel > furthest:
                furthest = sel
            stops.append(sel)
        elif not going_up and sel < elevator.floor:
            if sel < furthest:
                furthest = sel
            stops.append(sel)

    # Hall calls in travel direction
    hc_list = hall_calls_up if going_up else hall_calls_down
    for hc in hc_list:
        if going_up and hc > elevator.floor:
            if hc > furthest:
                furthest = hc
            stops.append(hc)
        elif not going_up and hc < elevator.floor:
            if hc < furthest:
                furthest = hc
            stops.append(hc)

    # Bypass overshoot: car can't stop, minimum overshoot past current position
    if bypass_overshoot > 0 and furthest == elevator.floor:
        if going_up:
            furthest = elevator.floor + bypass_overshoot
        else:
            furthest = max(1, elevator.floor - bypass_overshoot)

    # If car is in motion but we found no destinations, it must be going somewhere
    # Assume at least 1 floor of travel before it can reverse
    # "slowing" means car is decelerating but still 1-2 floors from its stop
    #
    # If car is in motion with no visible destinations, extend furthest by 1 floor
    # to avoid underestimating travel. But don't add it to stops - we don't know
    # if the car will actually stop there (selections/hall calls don't clear early
    # anymore thanks to the pending logic in the sniffer).
    #
    # EXCEPTION: If there's a hall call at the current floor in the travel direction,
    # the car is stopping HERE to serve it - don't extend. (Fix for 15549A)
    has_selection_at_floor = elevator.floor in (elevator.selections or [])
    hc_at_floor_in_travel_dir = (
        (going_up and elevator.floor in hall_calls_up) or
        (not going_up and elevator.floor in hall_calls_down)
    )

    if elevator.motion in ("moving", "slowing") and furthest == elevator.floor and not has_selection_at_floor and not hc_at_floor_in_travel_dir:
        if going_up:
            furthest = min(42, elevator.floor + 1)  # At least next floor up
        else:
            furthest = max(1, elevator.floor - 1)   # At least next floor down

    # UNEXPLAINED DISPATCH: If car is moving with svc_dir set to travel direction,
    # but no visible destinations in that direction, TKE likely knows something we don't.
    # This often happens when a hall call is about to appear (information lag).
    #
    # EXPRESS DISPATCH CHECK (fix for 2C362A): Before using a conservative mid-floor,
    # check if there's an opposite-direction call the car might be sent to directly.
    # TKE often sends a car going UP directly to a DOWN call floor where it will
    # reverse and serve that call. Use that call floor instead of default mid-floor.
    if not stops and elevator.motion in ("moving", "slowing"):
        svc_matches_travel = (
            (going_up and elevator.service_direction == "up") or
            (not going_up and elevator.service_direction == "down")
        )
        if svc_matches_travel:
            # Car is moving in svc_dir direction but no visible destinations
            # Check for EXPRESS DISPATCH: opposite-direction call ahead that
            # car might be sent to serve directly
            opposite_hc = hall_calls_down if going_up else hall_calls_up
            express_target = None

            if going_up:
                # Find DOWN calls above the car - potential express dispatch targets
                above_calls = [hc for hc in opposite_hc if hc > elevator.floor]
                if above_calls:
                    # Use the closest DOWN call as express dispatch target
                    express_target = min(above_calls)
            else:
                # Find UP calls below the car - potential express dispatch targets
                below_calls = [hc for hc in opposite_hc if hc < elevator.floor]
                if below_calls:
                    # Use the closest UP call as express dispatch target
                    express_target = max(below_calls)

            if express_target is not None:
                # Express dispatch likely - car sent directly to opposite call
                if going_up and express_target > furthest:
                    furthest = express_target
                elif not going_up and express_target < furthest:
                    furthest = express_target
            else:
                # No express dispatch target - fall back to mid-floor estimate
                if going_up and furthest < 25:
                    furthest = 25  # Assume might go to mid-high floor
                elif not going_up and furthest > 15:
                    furthest = 15  # Assume might go to mid-low floor

    return furthest, list(set(stops))


def _find_stops_on_path(start_floor: int, call_floor: int, call_direction: str,
                        elevator: ElevatorState, bank: int,
                        hall_calls_up: list, hall_calls_down: list,
                        include_selections: bool = True) -> Tuple[List[int], List[int], List[int]]:
    """Find intermediate stops between start_floor and call_floor.

    Returns (all_stop_floors, selection_stops, hall_call_stops).

    Note: call_direction is the direction the PASSENGER wants to go (e.g., "down" for F26 DOWN).
    But for hall call stops, we need the TRAVEL direction (which way car moves to reach call).
    A car going UP from F16 to F26 won't stop for DOWN calls - it picks them up on return.
    """
    stop_floors = []
    selection_stops = []
    hall_call_stops = []

    # TRAVEL direction is determined by floor positions, not call direction
    # Car going from F16 to F26 is traveling UP, regardless of call being DOWN
    travel_up = (call_floor > start_floor)

    # Floor range for "in path" check
    lo = min(start_floor, call_floor)
    hi = max(start_floor, call_floor)

    # Selections in the path
    if include_selections:
        for sel in elevator.selections:
            if lo < sel < hi:
                stop_floors.append(sel)
                selection_stops.append(sel)

    # Hall calls in the path
    # Only include hall calls that match the TRAVEL direction.
    # Car going UP stops for UP calls; car going DOWN stops for DOWN calls.
    # (A car going UP to serve a DOWN call won't stop for DOWN calls on the way up)
    hc_list = hall_calls_up if travel_up else hall_calls_down
    active_preds = state.active_predictions if bank == 1 else state.bank2_active_predictions

    for hc_floor in hc_list:
        if hc_floor == call_floor:
            continue
        if lo < hc_floor < hi:
            # Bank 2: single car serves all hall calls
            if bank == 2:
                stop_floors.append(hc_floor)
                hall_call_stops.append(hc_floor)
            else:
                # Bank 1: only include if this car is explicitly predicted to serve it
                hc_pred = active_preds.get((hc_floor, call_direction))
                if hc_pred is not None and hc_pred.predicted_car == elevator.car_id:
                    stop_floors.append(hc_floor)
                    hall_call_stops.append(hc_floor)

    return list(set(stop_floors)), selection_stops, hall_call_stops


def _build_stops_detail(stop_floors: list, bank: int, car_id: int,
                        stop_types: dict = None) -> list:
    """Build detailed breakdown for each stop floor."""
    detail = []
    for f in sorted(stop_floors):
        floor_time = get_stop_duration(f, bank, car_id)
        stype = stop_types.get(f, "stop") if stop_types else "stop"
        entry = {"floor": f, "type": stype, "time": round(floor_time, 1)}
        if car_id is not None and timing_loader.loaded:
            ct = timing_loader.get_car_timing(car_id)
            entry.update({
                "decel": round(ct.get("deceleration_time", 5.9), 1),
                "door_open": round(ct.get("aligning_time", 1.5), 1),
                "dwell": round(timing_loader.get_dwell_time_for_car(car_id, f), 1),
                "door_close": round(ct.get("door_locked_time", 2.5), 1),
            })
        detail.append(entry)
    return detail


def _calculate_door_time(elevator: ElevatorState, call_floor: int,
                         phases: dict) -> Tuple[float, Optional[dict]]:
    """Calculate door delay if car is currently stopped/dwelling.

    Returns (door_time_seconds, breakdown_dict_or_None).
    """
    if elevator.motion not in ("stopped", "aligning", "door_locked", "leveling"):
        return 0, None

    avg_dwell = phases.get("avg_dwell_time", 8.0)
    door_open_time = phases.get("aligning_time", 1.5)
    door_close_time = phases.get("door_locked_time", 2.5)
    at_call_floor = (elevator.floor == call_floor)

    open_c = 0
    dwell_c = 0
    close_c = 0
    reason = ""

    if at_call_floor:
        if elevator.door == "open":
            return 0, None  # Already open at call floor — instant
        elif elevator.door == "opening":
            open_c = door_open_time * 0.5
            reason = "at call floor, door opening"
        else:
            open_c = door_open_time
            reason = "at call floor, door open only"
    elif elevator.motion == "door_locked":
        # Doors locked, departure imminent - only count remaining time
        # Check this BEFORE door=="open" since protocol may still report door as open
        close_c = door_close_time * 0.5
        reason = "door locked"
    elif elevator.door == "opening":
        # Door is actively opening - count remaining open + full dwell + close
        # IMPORTANT: Check this BEFORE door=="open" because door field
        # may briefly show "opening" before transitioning to "open"
        open_c = door_open_time * 0.5
        dwell_c = avg_dwell
        close_c = door_close_time
        reason = f"door opening at F{elevator.floor}, +dwell+close"
    elif elevator.door == "open":
        if elevator.door_opened_at:
            elapsed = time.time() - elevator.door_opened_at
            if elapsed > avg_dwell:
                # Door open longer than average - just wait for close
                # ETA naturally holds steady as real time passes
                close_c = door_close_time
                reason = f"door open {elapsed:.1f}s (>{avg_dwell:.1f}s avg), waiting for close"
            else:
                remaining = avg_dwell - elapsed
                dwell_c = remaining
                close_c = door_close_time
                reason = f"door open {elapsed:.1f}s, {remaining:.1f}s remaining +close"
        else:
            dwell_c = avg_dwell
            close_c = door_close_time
            reason = f"door open at F{elevator.floor}, dwell+close"
    else:
        return 0, None  # Door closed, ready to go

    total = open_c + dwell_c + close_c
    if total <= 0:
        return 0, None

    return total, {
        "time": round(total, 1),
        "reason": reason,
        "motion": elevator.motion,
        "door_state": elevator.door,
        "open_time": round(open_c, 1) if open_c > 0 else None,
        "dwell_time": round(dwell_c, 1) if dwell_c > 0 else None,
        "close_time": round(close_c, 1) if close_c > 0 else None,
    }


def calculate_eta(elevator: ElevatorState, call_floor: int, call_direction: str,
                  bank: int = 1, return_breakdown: bool = False,
                  committed_calls: list = None,
                  exclude_calls: list = None) -> Optional[float]:
    """Estimate time for elevator to reach call floor.

    Uses full-path calculation: builds ordered stop sequence and sums
    travel + dwell for each stop. Provides smooth, monotonically decreasing ETAs.

    Args:
        committed_calls: List of (floor, direction) tuples this car is already
                        predicted to serve (from active_predictions)
        exclude_calls: List of (floor, direction) tuples to exclude from path
                      (calls assigned to other cars in greedy assignment)

    If return_breakdown=True, returns (eta, breakdown_dict).
    """
    if elevator.floor is None:
        return (None, None) if return_breakdown else None

    return calculate_full_path_eta(
        elevator, call_floor, call_direction, bank,
        committed_calls=committed_calls,
        exclude_calls=exclude_calls,
        return_breakdown=return_breakdown
    )


def _infer_hall_call_direction(elevator: ElevatorState) -> Optional[str]:
    """Infer hall call direction from stop_reason or svc_dir when no visible hall call.

    Used when a car is stopped at a floor with no active hall calls and no selections,
    but we need to know if a hall call passenger recently boarded.

    Returns "up", "down", or None.
    """
    stop_reason = elevator.stop_reason
    door_open_or_opening = elevator.door in ("open", "opening")
    waiting_for_input = (
        elevator.door in ("closed", "closing") and
        elevator.motion in ("stopped", "door_locked") and
        not elevator.selections
    )
    if not (door_open_or_opening or waiting_for_input):
        return None

    # Primary: stop_reason explicitly says hall_call
    if (stop_reason and stop_reason.get("type") == "hall_call" and
            stop_reason.get("floor") == elevator.floor):
        sr_dir = stop_reason.get("direction")
        if sr_dir in ("up", "down"):
            return sr_dir

    # Fallback: svc_dir set with door open, no selections — passenger likely boarding
    if door_open_or_opening and not elevator.selections:
        svc = elevator.service_direction
        if svc in ("up", "down"):
            return svc

    return None


def _is_departing(elevator: ElevatorState) -> Tuple[bool, Optional[str]]:
    """Check if car is departing (committed to leave, won't serve new hall call).

    Returns (is_departing, reason).
    """
    selections = elevator.selections or []
    # Selections at floors other than where the car is currently parked mean
    # the car is committed to deliver those passengers — it's not available
    # for an immediate-board bonus on this floor regardless of door state.
    pending_destinations = [s for s in selections if s != elevator.floor]

    if pending_destinations and elevator.motion in ("stopped", "aligning", "door_locked"):
        # During the door closing → closed → door_locked transition, the car
        # is "stopped" but has passenger destinations queued. Previously this
        # branch only fired on door=="closing" or motion=="door_locked",
        # missing the brief stopped+closed window between them. 665 instances
        # of this transient bug were found in 200k Bank-1 snapshots, all
        # producing the same flicker: F1/up ETA briefly drops to 1 s while
        # the car is actually committed to depart to its selection floor.
        return True, f"selections {pending_destinations} pending — about to depart"

    # Legacy fall-through (still useful for selections-at-current-floor edge cases)
    if selections and (elevator.door == "closing" or elevator.motion == "door_locked"):
        return True, f"door closing with selections {selections}"
    if elevator.motion == "door_locked" and elevator.is_parking:
        return True, "door closing, heading to parking"
    return False, None


def _reversal_reason(reason_code: str, elevator: ElevatorState,
                     call_floor: int, travel_dir: str) -> str:
    """Human-readable reversal reason for breakdown."""
    if reason_code == "call_behind":
        return f"car at F{elevator.floor} heading {travel_dir}, call at F{call_floor} is behind"
    elif reason_code == "wrong_direction":
        return f"car committed {travel_dir}, call needs {('down' if travel_dir == 'up' else 'up')} service"
    elif reason_code == "bypass":
        dist = abs(elevator.floor - call_floor)
        return f"moving {travel_dir}, {dist} floor(s) away, can't decelerate"
    return f"reversal needed ({reason_code})"


def score_car_eta(elevator: ElevatorState, call_floor: int, call_direction: str,
                  bank: int = 1, committed_calls: list = None,
                  exclude_calls: list = None,
                  prev_window_state: dict = None,
                  hall_calls_up: list = None,
                  hall_calls_down: list = None,
                  window_seconds: int = None,
                  is_dispatch_responder: bool = False) -> Tuple[float, float, dict]:
    """
    Enhanced ETA-based scoring with load balancing and dispatch factors.

    Base score = -ETA (lower ETA = higher score), then adjustments:
    - Load penalty: More selections = more passengers = penalize
    - Moving bonus: Prefer cars already moving in correct direction
    - Parking queue: First car parked at F1 gets bonus for UP calls
    - Slowing direction: Bonus/penalty based on svc_dir when slowing

    Args:
        committed_calls: List of (floor, direction) tuples this car is already
                        predicted to serve (from active_predictions)
        exclude_calls: List of (floor, direction) tuples to exclude from path
                      (calls assigned to other cars)
        prev_window_state: Car state from previous prediction window (for transition tracking)
        hall_calls_up: List of floors with active UP hall calls
        hall_calls_down: List of floors with active DOWN hall calls
        window_seconds: Prediction window (0, 2, 4, ...) or None for ambient

    Returns (score, eta, breakdown).
    """
    if elevator.floor is None:
        return -1000, 0, {"offline": True}

    eta, breakdown = calculate_eta(elevator, call_floor, call_direction, bank,
                                   return_breakdown=True, committed_calls=committed_calls,
                                   exclude_calls=exclude_calls)
    if eta is None:
        return -1000, 0, {"no_eta": True}

    original_eta = eta  # Save for debugging if heuristics correct it

    # Get scoring parameters
    scoring = _STATIC_DEFAULTS.get("scoring", {})
    load_penalty_per_sel = scoring.get("load_penalty_per_selection", 2.0)
    moving_bonus = scoring.get("moving_correct_dir_bonus", 3.0)
    idle_at_floor_bonus = scoring.get("idle_at_call_floor_bonus", 5.0)
    parking_queue_bonus = scoring.get("parking_queue_bonus", 2.0)

    # Get linear speed for parking reversal penalty
    linear_params = timing_loader.get_linear_travel_params(elevator.car_id)
    linear_speed = linear_params.get("linear_speed", 0.894)

    # Base score = -ETA
    score = -eta
    adjustments = {}

    # ═══════════════════════════════════════════════════════════════════════
    # 0. BYPASS RISK CHECK: Car physically cannot stop in time
    # ═══════════════════════════════════════════════════════════════════════
    # If car is moving too fast and too close to call floor, it will bypass.
    # This is not a "detour" — it's physically impossible to stop.
    # Re-evaluated at every window: the gate `motion == "moving"` already
    # excludes slowing/dispatched cars (a dispatched car is decelerating, not
    # cruising at full speed), so we don't need a sticky-held exclusion to
    # protect dispatched cars. If a car was excluded at W0 and remains in
    # the same fast-cruise state at W2/W4, the same condition fires; if it
    # has slowed (i.e. is now stopping at the call floor), the exclusion
    # naturally releases.
    if elevator.motion == "moving" and elevator.floor != call_floor:
        travel_dir = _effective_travel_direction(elevator)
        # Only check bypass if car is moving TOWARD call floor in correct direction
        going_toward = (travel_dir == "up" and call_floor > elevator.floor) or \
                       (travel_dir == "down" and call_floor < elevator.floor)
        direction_matches = (travel_dir == call_direction)

        if going_toward and direction_matches:
            bypass_floors = _get_bypass_risk_floors(elevator, call_floor)
            distance = abs(elevator.floor - call_floor)
            if 0 < distance <= bypass_floors:
                # Car CANNOT stop in time - exclude it with massive penalty
                bypass_penalty = 100.0  # Effectively removes car from consideration
                score -= bypass_penalty
                adjustments["bypass_risk"] = {
                    "penalty": bypass_penalty,
                    "distance": distance,
                    "bypass_floors": bypass_floors,
                    "speed": round(elevator.current_speed, 2) if elevator.current_speed else None,
                    "reason": f"moving too fast, {distance} floors away but needs {bypass_floors} to stop"
                }
                # Return early - no point calculating other adjustments
                breakdown["adjustments"] = adjustments
                breakdown["total_score"] = score
                breakdown["bypass_excluded"] = True
                return score, eta, breakdown

    # ═══════════════════════════════════════════════════════════════════════
    # 1. LOAD PENALTY: More selections = more passengers = car is "fuller"
    # ═══════════════════════════════════════════════════════════════════════
    # Per ETD research: "When a car is almost full, another car may be allocated"
    # Selections are a proxy for passenger load
    selection_count = len(elevator.selections)
    if selection_count > 0:
        load_penalty = selection_count * load_penalty_per_sel
        score -= load_penalty
        adjustments["load_penalty"] = {
            "selections": selection_count,
            "penalty": round(load_penalty, 1),
            "reason": f"{selection_count} selections = {selection_count} passengers (est.)"
        }

    # ═══════════════════════════════════════════════════════════════════════
    # 2. MOVING IN CORRECT DIRECTION BONUS
    # ═══════════════════════════════════════════════════════════════════════
    # Prefer cars already moving toward the call in the right direction
    # - Saves startup time (already moving)
    # - More certain dispatch (TKE already committed this car)
    # - Skip for parking cars: they're heading to parking, not to serve calls
    if elevator.motion in ("moving", "slowing"):
        travel_dir = _effective_travel_direction(elevator)
        call_ahead = (
            (travel_dir == "up" and call_floor > elevator.floor) or
            (travel_dir == "down" and call_floor < elevator.floor)
        )
        if call_ahead and travel_dir == call_direction and not elevator.is_parking:
            score += moving_bonus
            adjustments["moving_bonus"] = {
                "bonus": round(moving_bonus, 1),
                "reason": f"already moving {travel_dir} toward F{call_floor} {call_direction.upper()}"
            }

    # ═══════════════════════════════════════════════════════════════════════
    # 2b. PARKING REVERSAL PENALTY
    # ═══════════════════════════════════════════════════════════════════════
    # Car is parking and moving AWAY from call — must decelerate, stop,
    # dwell, then reverse. The ETA path builder accounts for the extra
    # distance but not the overshoot (car needs 3-5 floors to decelerate)
    # or the reversal dwell.
    if elevator.is_parking and elevator.motion in ("moving", "slowing"):
        travel_dir = _effective_travel_direction(elevator)
        moving_away = (
            (travel_dir == "up" and call_floor < elevator.floor) or
            (travel_dir == "down" and call_floor > elevator.floor)
        )
        if moving_away:
            overshoot_floors = 3
            overshoot_travel = overshoot_floors * linear_speed
            reversal_dwell = 4.0
            parking_reversal_penalty = overshoot_travel + reversal_dwell
            eta += parking_reversal_penalty
            score -= parking_reversal_penalty
            adjustments["parking_reversal"] = {
                "eta_added": round(parking_reversal_penalty, 1),
                "overshoot_floors": overshoot_floors,
                "reversal_dwell": reversal_dwell,
                "travel_dir": travel_dir,
                "reason": f"parking {travel_dir}, must reverse to reach F{call_floor} {call_direction.upper()}"
            }

    # ═══════════════════════════════════════════════════════════════════════
    # 3. IDLE AT CALL FLOOR BONUS
    # ═══════════════════════════════════════════════════════════════════════
    # Car already at the call floor with matching potential direction
    # BUT: Skip if car is departing (door_locked with stop_reason=selection or is_parking)
    if elevator.floor == call_floor and elevator.motion in ("stopped", "aligning", "door_locked"):
        svc = elevator.service_direction

        is_departing, departing_reason = _is_departing(elevator)

        if is_departing:
            # Don't give bonus - car is leaving, not available
            adjustments["at_floor_no_bonus"] = {
                "reason": f"at F{call_floor} but departing ({departing_reason})"
            }
        elif svc in (None, "none") or svc == call_direction:
            score += idle_at_floor_bonus
            adjustments["at_floor_bonus"] = {
                "bonus": round(idle_at_floor_bonus, 1),
                "reason": f"already at F{call_floor}, can serve immediately"
            }

    # ═══════════════════════════════════════════════════════════════════════
    # 3b. DISPATCH SIGNAL BONUS (svc_dir matches at call floor)
    # ═══════════════════════════════════════════════════════════════════════
    # When a car at the call floor has svc_dir matching the call direction,
    # TKE has explicitly dispatched it for this call. This is a strong signal
    # that should override stickiness.
    dispatch_signal_bonus = 10.0
    if elevator.floor == call_floor and elevator.service_direction == call_direction:
        if elevator.motion in ("stopped", "aligning", "door_locked"):
            score += dispatch_signal_bonus
            adjustments["dispatch_signal_bonus"] = {
                "bonus": dispatch_signal_bonus,
                "svc_dir": elevator.service_direction,
                "reason": f"at F{call_floor} with svc_dir={call_direction}, TKE dispatch signal"
            }

    # ═══════════════════════════════════════════════════════════════════════
    # 3d. SOLE SELECTION AT CALL FLOOR BONUS
    # ═══════════════════════════════════════════════════════════════════════
    # When the call floor is the car's only in-cabin selection, the car will
    # stop here anyway with no further trips. Strong signal it can serve the call.
    sole_selection_bonus = 5.0
    if (elevator.selections and
        len(elevator.selections) == 1 and
        elevator.selections[0] == call_floor):
        score += sole_selection_bonus
        adjustments["sole_selection_bonus"] = {
            "bonus": sole_selection_bonus,
            "reason": f"only selection is F{call_floor}, no further trips planned"
        }

    # ═══════════════════════════════════════════════════════════════════════
    # 4. F1 ARRIVING BONUS (for UP calls from lobby)
    # ═══════════════════════════════════════════════════════════════════════
    # TKE opportunistically uses cars arriving at F1 to serve F1 Up calls,
    # even if the car was coming for a floor selection or other reason.
    # A car that's leveling/slowing at F1 will almost certainly serve the call.
    f1_arriving_bonus = 8.0  # Strong bonus for imminent arrival
    if call_floor == 1 and call_direction == "up" and elevator.floor == 1:
        if elevator.motion in ("leveling", "slowing"):
            score += f1_arriving_bonus
            adjustments["f1_arriving_bonus"] = {
                "bonus": f1_arriving_bonus,
                "motion": elevator.motion,
                "reason": f"car {elevator.motion} at F1, TKE will use opportunistically"
            }

    # ═══════════════════════════════════════════════════════════════════════
    # 4b. SLOWING DIRECTION ADJUSTMENT
    # ═══════════════════════════════════════════════════════════════════════
    # When a car is slowing/leveling, its service_direction tells us a lot:
    # - svc_dir matches call: Car is stopping FOR this direction → big bonus
    # - svc_dir opposite: Car is at reversal point → bonus (reversal imminent)
    #   UNLESS there's a competing hall call in car's direction nearby
    # - svc_dir none + is_parking: Going to parking, won't serve us → penalty
    # - svc_dir none + not parking: Uncommitted → neutral
    #
    # Skip this for F1 Up calls since f1_arriving_bonus handles that case
    if elevator.motion in ("slowing", "leveling") and not (call_floor == 1 and call_direction == "up"):
        svc_dir = elevator.service_direction
        distance_to_call = abs(elevator.floor - call_floor)

        # Only apply within reasonable distance (car is near enough to matter)
        if distance_to_call <= 5:
            if svc_dir == call_direction:
                # Car is stopping for calls in OUR direction - but verify car isn't
                # traveling OPPOSITE (passing through on way to another floor)
                # Example: Car at F19 going UP with svc_dir=down, passing F19 on way to F20
                # The svc_dir=down means it will serve DOWN calls AFTER going up, not now
                car_traveling_opposite = (
                    elevator.direction is not None and
                    elevator.direction not in ("none", None) and
                    elevator.direction != call_direction
                )

                if car_traveling_opposite and distance_to_call > 0:
                    # Car is passing through in opposite direction, not stopping for this call
                    # Don't give the bonus - ETA already accounts for reversal
                    # BUT if car is AT the call floor (distance=0), it's stopping here!
                    adjustments["slowing_direction_note"] = {
                        "note": f"svc_dir={svc_dir} matches but car traveling {elevator.direction} (opposite) - passing through, no bonus"
                    }
                else:
                    # Car is actually stopping for this direction - strong signal
                    slowing_match_bonus = 15.0
                    score += slowing_match_bonus
                    adjustments["slowing_direction_bonus"] = {
                        "bonus": slowing_match_bonus,
                        "svc_dir": svc_dir,
                        "reason": f"slowing with svc_dir={svc_dir} matches {call_direction} call"
                    }
            elif svc_dir in ("up", "down") and svc_dir != call_direction:
                # Car has opposite direction - check for competing hall calls
                # Competing = hall call in car's svc_dir within 2 floors of car
                if svc_dir == "up":
                    competing_calls = hall_calls_up or []
                else:
                    competing_calls = hall_calls_down or []

                # Check if any competing call is within 2 floors of where car is slowing
                has_competing = any(
                    abs(hc - elevator.floor) <= 2
                    for hc in competing_calls
                )

                if has_competing:
                    # Car is stopping for a different call, not reversing yet
                    # Neutral - ETA already accounts for this stop
                    pass
                elif len(competing_calls) == 0:
                    # svc_dir is set but NO visible hall calls in that direction!
                    # Ambiguous state - could be lingering from previous run, or serving
                    # a selection we can't see. Don't assume reversal is imminent.
                    adjustments["slowing_ambiguous_note"] = {
                        "note": f"svc_dir={svc_dir} but no {svc_dir} calls visible, ambiguous state - no reversal bonus"
                    }
                else:
                    # Calls exist in svc_dir direction but none nearby (>2 floors away)
                    # Car has finished serving nearby calls and is at reversal point
                    # After this stop, it will serve our direction
                    reversal_imminent_bonus = 8.0
                    score += reversal_imminent_bonus
                    adjustments["slowing_direction_bonus"] = {
                        "bonus": reversal_imminent_bonus,
                        "svc_dir": svc_dir,
                        "reason": f"slowing with opposite svc_dir={svc_dir}, reversal imminent (distant {svc_dir} calls exist but none nearby)"
                    }
            elif svc_dir in (None, "none"):
                # No service direction assigned
                if elevator.is_parking:
                    # Heading to parking - won't serve our call
                    parking_slowing_penalty = 8.0
                    score -= parking_slowing_penalty
                    adjustments["slowing_direction_penalty"] = {
                        "penalty": parking_slowing_penalty,
                        "is_parking": True,
                        "reason": "slowing to parking destination, won't serve hall call"
                    }
                else:
                    # Uncommitted - could go either way
                    # Check previous svc_dir for grace period (avoid penalizing during transition)
                    prev_svc = prev_window_state.get("service_direction") if prev_window_state else None
                    if prev_svc == call_direction:
                        # Was just serving our direction, might be transitioning
                        adjustments["slowing_direction_note"] = {
                            "note": "svc_dir transitioning from matching direction, grace period"
                        }
                    # Otherwise neutral - no adjustment

    # ═══════════════════════════════════════════════════════════════════════
    # 5. F1 PARKING QUEUE BONUS (for UP calls from lobby)
    # ═══════════════════════════════════════════════════════════════════════
    # TKE dispatches parked cars in FIFO order - first parked = first dispatched
    # Only for cars that are parked and available, NOT cars actively heading to parking
    if call_floor == 1 and call_direction == "up" and elevator.floor == 1 and not elevator.is_parking:
        parking_q = state.parking_queue.get(bank, [])
        if elevator.car_id in parking_q:
            queue_pos = parking_q.index(elevator.car_id)
            if queue_pos == 0:
                # First in queue - strong bonus
                score += parking_queue_bonus * 2
                adjustments["parking_queue_bonus"] = {
                    "bonus": round(parking_queue_bonus * 2, 1),
                    "position": 1,
                    "reason": "first in F1 parking queue"
                }
            elif queue_pos == 1:
                # Second in queue - small bonus
                score += parking_queue_bonus * 0.5
                adjustments["parking_queue_bonus"] = {
                    "bonus": round(parking_queue_bonus * 0.5, 1),
                    "position": 2,
                    "reason": "second in F1 parking queue"
                }

    # ═══════════════════════════════════════════════════════════════════════
    # 5a. DISPATCH START BONUS (car just started moving toward call)
    # ═══════════════════════════════════════════════════════════════════════
    # When a car transitions stopped → moving with svc_dir set, and is heading
    # toward the call floor, this is a strong signal TKE dispatched it for this call.
    # Give a significant bonus (equivalent to ~10s ETA advantage).
    dispatch_start_bonus = 10.0  # Strong signal worth ~10s ETA advantage

    if prev_window_state:
        prev_motion = prev_window_state.get("motion", "stopped")
        was_stopped = prev_motion in ("stopped", "door_open", "door_locked", "leveling")
        now_moving = elevator.motion in ("moving", "brake_release")
        has_svc = elevator.service_direction == call_direction

        if was_stopped and now_moving and has_svc:
            # Guard: if car had selections at previous window, it was already going to move
            # for those selections — the stopped→moving transition isn't a dispatch signal (52AB05)
            prev_selections = prev_window_state.get("selections", []) if prev_window_state else []
            if not prev_selections:
                # Car was idle (no pending selections) and just started moving
                # Check if heading toward call floor
                call_above = call_floor > elevator.floor
                call_below = call_floor < elevator.floor
                heading_toward = (
                    (call_above and elevator.direction == "up") or
                    (call_below and elevator.direction == "down")
                )

                if heading_toward:
                    score += dispatch_start_bonus
                    adjustments["dispatch_start_bonus"] = {
                        "bonus": round(dispatch_start_bonus, 1),
                        "prev_motion": prev_motion,
                        "svc_dir": elevator.service_direction,
                        "reason": f"just started moving toward F{call_floor} with svc={elevator.service_direction}"
                    }

    # ═══════════════════════════════════════════════════════════════════════
    # 5b. COMMITTED SVC_DIR BONUS (car stopped but committed to serve this direction)
    # ═══════════════════════════════════════════════════════════════════════
    # When a car is stopped (e.g., door dwell) but has svc_dir matching the call direction,
    # TKE has already committed it to serve. Give a bonus even before it starts moving.
    # This is weaker than dispatch_start_bonus (car actually moving) but still significant.
    stopped_states = ("stopped", "door_open", "aligning", "door_locked", "leveling")
    if (elevator.motion in stopped_states and
        elevator.service_direction == call_direction and
        elevator.floor != call_floor and  # Not already at call floor (different bonus)
        "dispatch_start_bonus" not in adjustments):  # Don't double-count
        committed_svc_bonus = 5.0  # Weaker signal than dispatch_start (10.0)
        score += committed_svc_bonus
        adjustments["committed_svc_dir_bonus"] = {
            "bonus": round(committed_svc_bonus, 1),
            "svc_dir": elevator.service_direction,
            "motion": elevator.motion,
            "reason": f"stopped at F{elevator.floor} with svc_dir={call_direction}, committed to serve"
        }

    # ═══════════════════════════════════════════════════════════════════════
    # 5c. DISPATCH RESPONSE MEMORY (car started moving after hall call appeared)
    # ═══════════════════════════════════════════════════════════════════════
    # Persists across windows — dispatch_start_bonus only fires once at transition.
    # Captures dispatch signal even when svc_dir doesn't match call_direction
    # (e.g., car goes UP to reach a DOWN call, so svc_dir=up != call_dir=down).
    if is_dispatch_responder and "dispatch_start_bonus" not in adjustments:
        dispatch_resp_bonus = 10.0
        score += dispatch_resp_bonus
        adjustments["dispatch_response_memory"] = {
            "bonus": dispatch_resp_bonus,
            "reason": "car started moving after hall call (dispatch memory)"
        }

    # ═══════════════════════════════════════════════════════════════════════
    # 6. EXISTING PASSENGER DELAY PENALTY (ETD consideration)
    # ═══════════════════════════════════════════════════════════════════════
    # If car has selections, adding this stop delays those passengers
    # Heavier penalty if the stop is "out of the way"
    if selection_count > 0 and elevator.motion in ("moving", "slowing"):
        travel_dir = _effective_travel_direction(elevator)
        # Check if call floor is on the current path
        on_path, path_reason = _is_call_on_path(elevator, call_floor, call_direction, travel_dir,
                                                 hall_calls_up=hall_calls_up, hall_calls_down=hall_calls_down)
        if not on_path:
            # Check why the call is not on path
            if path_reason == "bypass":
                # Car cannot physically stop - should have been caught earlier, but handle it
                bypass_penalty = 100.0
                score -= bypass_penalty
                adjustments["bypass_risk_late"] = {
                    "penalty": bypass_penalty,
                    "reason": "car moving too fast to stop (caught in detour check)"
                }
            elif path_reason == "slowing_for_selection":
                # Car is decelerating toward a selection, will bypass this call
                slowing_penalty = 50.0
                score -= slowing_penalty
                adjustments["slowing_for_selection"] = {
                    "penalty": slowing_penalty,
                    "reason": "car slowing for selection, will bypass hall call"
                }
            else:
                # Regular detour (call_behind, wrong_direction, etc.).
                # Flat -1 s per delayed passenger. A scaled formula
                # (selection_count × min(2 × distance × linear_speed, 30s))
                # was tried briefly but was empirically too aggressive —
                # 7-day Bank-1 replay attribution showed it cost 46 dispatch
                # picks on this slice (the heavy penalty pushed the
                # dispatcher to pick more distant cars when the loaded car
                # was actually TKE's pick).
                detour_penalty = selection_count * 1.0
                score -= detour_penalty
                adjustments["detour_penalty"] = {
                    "penalty": round(detour_penalty, 1),
                    "reason": f"detour delays {selection_count} existing passengers ({path_reason})"
                }

    # ═══════════════════════════════════════════════════════════════════════
    # 7. CALL AGE BONUS (fairness - older calls get priority boost)
    # ═══════════════════════════════════════════════════════════════════════
    # TKE likely prioritizes older waiting calls to prevent starvation
    AGE_THRESHOLD = 10.0  # Start boosting after 10 seconds
    AGE_BONUS_RATE = 0.5  # +0.5 score per second over threshold

    timestamps = state.hall_call_timestamps if bank == 1 else state.bank2_hall_call_timestamps
    call_first_seen = timestamps.get((call_floor, call_direction))
    if call_first_seen:
        call_age = time.time() - call_first_seen
        if call_age > AGE_THRESHOLD:
            age_bonus = (call_age - AGE_THRESHOLD) * AGE_BONUS_RATE
            score += age_bonus
            adjustments["age_bonus"] = {
                "bonus": round(age_bonus, 1),
                "call_age": round(call_age, 1),
                "reason": f"waiting {call_age:.0f}s, boost for fairness"
            }

    breakdown["adjustments"] = adjustments
    breakdown["base_score"] = round(-eta, 1)
    breakdown["total_score"] = round(score, 1)
    breakdown["scoring_method"] = "eta_enhanced"
    return score, eta, breakdown


def check_slowing_override(call_floor: int, call_direction: str,
                           car_states: dict, current_predicted_car: int) -> Optional[int]:
    """
    Check if any car is slowing/stopped at the call floor with matching service direction
    or stop_reason. This indicates the TKE dispatch has already committed this car.

    Returns car_id to override to, or None if no override needed.

    Note: a previous version filtered out cars in `bypass_excluded_cars`. That was
    redundant — bypass-risk cars have `motion == "moving"`, but the override
    conditions below require `motion in (slowing, stopped)`, so a cruising car
    can't satisfy the override anyway.
    """
    for car_id, car_state in car_states.items():
        car_id_int = int(car_id)
        if car_id_int == current_predicted_car:
            continue
        if car_state.get("floor") != call_floor:
            continue

        motion = car_state.get("motion")
        svc_dir = car_state.get("service_direction")
        stop_reason = car_state.get("stop_reason")

        # Check 1: Slowing with matching service_direction
        if motion == "slowing" and svc_dir == call_direction:
            return car_id_int

        # Check 2: Stopped with matching service_direction
        if motion == "stopped" and svc_dir == call_direction:
            return car_id_int

        # Check 3: Stopped with stop_reason matching this hall call
        if (motion == "stopped" and stop_reason and
            stop_reason.get("type") == "hall_call" and
            stop_reason.get("floor") == call_floor and
            stop_reason.get("direction") == call_direction):
            return car_id_int

    return None


# ═══════════════════════════════════════════════════════════════════════════
# Confidence Calculation Helpers
# ═══════════════════════════════════════════════════════════════════════════

def no_intervening_stops(
    car_floor: int,
    call_floor: int,
    selections: List[int],
    hall_calls_up: List[int],
    hall_calls_down: List[int]
) -> bool:
    """
    Check if there are any stops between car and call floor.

    For 100% confidence, we need a clear path with no intervening
    hall calls or floor selections.
    """
    if car_floor < call_floor:
        # Car going up
        intervening = set(range(car_floor + 1, call_floor))
        hall_calls = set(hall_calls_up)
    else:
        # Car going down
        intervening = set(range(call_floor + 1, car_floor))
        hall_calls = set(hall_calls_down)

    # Check hall calls in intervening range
    if intervening & hall_calls:
        return False

    # Check selections in intervening range
    if intervening & set(selections):
        return False

    return True


def count_viable_cars(
    car_states: Dict[int, dict],
    call_direction: str
) -> int:
    """
    Count cars that could potentially serve this call.

    A car is NOT viable if:
    - Offline or in independent service
    - Committed to opposite direction (can't switch mid-run)
    """
    count = 0
    for car_id, car in car_states.items():
        # Skip excluded cars (no elevator state available)
        if car.get("excluded"):
            continue
        # Skip offline/independent
        if car.get("motion") == "offline":
            continue
        if car.get("is_independent_service"):
            continue
        # Skip cars committed to opposite direction
        svc_dir = car.get("service_direction")
        if svc_dir and svc_dir not in ("none", call_direction):
            continue
        count += 1
    return count


def count_car_changes(window_predictions):
    """Count how many times predicted_car changed across windows."""
    if len(window_predictions) < 2:
        return 0
    sorted_windows = sorted(window_predictions.keys())
    changes = 0
    prev_car = window_predictions[sorted_windows[0]].predicted_car
    for w in sorted_windows[1:]:
        curr_car = window_predictions[w].predicted_car
        if curr_car is not None and prev_car is not None and curr_car != prev_car:
            changes += 1
        if curr_car is not None:
            prev_car = curr_car
    return changes


def calculate_confidence(
    predicted_car: int,
    car_state: dict,
    call_floor: int,
    call_direction: str,
    bank: int,
    all_car_states: Dict[int, dict],
    hall_calls_up: List[int],
    hall_calls_down: List[int],
    best_eta: float,
    second_best_eta: Optional[float]
) -> Tuple[float, str]:
    """
    Calculate prediction confidence using explicit 100% certainty rules.

    Returns (confidence, reason) tuple.

    100% Certainty Rules:
    1. Single car bank (Bank 2)
    2. Arriving at call floor (leveling/aligning + at floor + svc_dir match)
    3. Slowing with clear path (within 3 floors + no intervening stops)
    4. Only viable car (others offline/opposite direction)
    5. Door open/opening serving (at floor + door open/opening + svc_dir match;
       at terminal floors F1/F42, svc_dir ignored — only one direction possible)
    6. Extreme ETA dominance (best ≤5s, second ≥40s)
    """
    # Rule 1: Single car bank
    if bank == 2:
        return 1.0, "single car bank"

    pred_floor = car_state.get("floor", 0)
    pred_motion = car_state.get("motion", "stopped")
    pred_svc_dir = car_state.get("service_direction")
    pred_door = car_state.get("door", "closed")
    pred_selections = car_state.get("selections", [])

    distance = abs(pred_floor - call_floor) if pred_floor else 99
    svc_match = pred_svc_dir == call_direction

    # Rule 2: Arriving at call floor
    if (pred_motion in ("leveling", "aligning")
        and distance == 0
        and svc_match):
        return 1.0, "arriving at call floor"

    # Rule 5: Door open/opening serving
    # "opening" is as definitive as "open" — door mechanism has physically committed.
    # At terminal floors (F1=UP only, F42=DOWN only), svc_dir is irrelevant —
    # there's only one possible direction. On mid-floors, require svc_dir match.
    is_terminal = (call_floor == 1 and call_direction == "up") or \
                  (call_floor == 42 and call_direction == "down")
    if distance == 0 and pred_door in ("open", "opening"):
        if svc_match or is_terminal:
            return 1.0, "door open serving" if svc_match else "door open at terminal floor"

    # Rule 3: Slowing with clear path
    if (pred_motion == "slowing"
        and distance <= 3
        and svc_match):
        if no_intervening_stops(pred_floor, call_floor, pred_selections,
                                 hall_calls_up, hall_calls_down):
            return 1.0, "slowing with clear path"

    # Rule 4: Only viable car
    viable_count = count_viable_cars(all_car_states, call_direction)
    if viable_count == 1:
        return 1.0, "only viable car"

    # Rule 6: Extreme ETA dominance
    if (best_eta is not None and best_eta <= 5.0
        and second_best_eta is not None
        and second_best_eta >= 40.0):
        return 1.0, "extreme ETA advantage"

    # Same-floor ambiguity: if multiple cars are stopped at the call floor,
    # cap confidence until service_direction disambiguates
    cars_at_call_floor = []
    for cid, cs in all_car_states.items():
        if (cs.get("floor") == call_floor
            and cs.get("motion") in ("stopped", "door_locked", "aligning")
            and not cs.get("is_independent_service")
            and cs.get("motion") != "offline"):
            cars_at_call_floor.append((cid, cs))

    if len(cars_at_call_floor) >= 2:
        svc_matches = [(cid, cs) for cid, cs in cars_at_call_floor
                       if cs.get("service_direction") == call_direction]

        if len(svc_matches) == 0:
            # No car has svc_dir yet — can't tell which one
            return 0.60, "multiple cars at floor, awaiting svc_dir"
        elif len(svc_matches) >= 2:
            # Multiple cars claim same svc_dir — use door open as tiebreaker
            pred_has_door_open = pred_door in ("open", "opening")
            others_have_door_open = any(
                cs.get("door") in ("open", "opening")
                for cid, cs in svc_matches if cid != predicted_car
            )
            if pred_has_door_open and not others_have_door_open:
                pass  # predicted car wins — fall through to normal confidence
            elif others_have_door_open and not pred_has_door_open:
                return 0.60, "multiple cars with svc_dir, other has door open"
            else:
                return 0.60, "multiple cars with svc_dir, no door tiebreak"
        elif svc_matches[0][0] != predicted_car:
            # The one car with svc_dir match is not our predicted car
            return 0.60, "other car has svc_dir match"

    # Non-100% tiers: start with position/direction confidence
    position_confidence = 0.60
    position_reason = "default"
    if distance == 0 and pred_motion == "stopped" and svc_match:
        position_confidence = 0.90
        position_reason = "at floor stopped"
    elif distance <= 3 and svc_match:
        position_confidence = 0.80
        position_reason = "nearby with direction match"
    elif distance <= 5 and svc_match:
        position_confidence = 0.70
        position_reason = "within 5 floors"

    # ETA gap boost: the bigger the gap to second-best, the more confident
    if second_best_eta is not None and best_eta is not None:
        eta_gap = second_best_eta - best_eta
        if eta_gap >= 30:
            eta_confidence = 0.95
            eta_reason = f"ETA gap {eta_gap:.0f}s"
        elif eta_gap >= 20:
            eta_confidence = 0.90
            eta_reason = f"ETA gap {eta_gap:.0f}s"
        elif eta_gap >= 10:
            eta_confidence = 0.80
            eta_reason = f"ETA gap {eta_gap:.0f}s"
        elif eta_gap >= 5:
            eta_confidence = 0.70
            eta_reason = f"ETA gap {eta_gap:.0f}s"
        else:
            eta_confidence = 0.60
            eta_reason = None
    else:
        eta_confidence = 0.60
        eta_reason = None

    # Take the higher of position-based and ETA-based confidence
    if eta_confidence > position_confidence:
        return eta_confidence, eta_reason
    return position_confidence, position_reason


def predict_dispatch(floor: int, direction: str, bank: int = 1, window_seconds: int = 0) -> Optional[Prediction]:
    """
    Predict which elevator will be dispatched to a hall call.

    Uses ETA-first model (lowest ETA wins) as the primary method.

    Args:
        floor: The floor where the hall call was made (1-42)
        direction: "up" or "down"
        bank: Bank number (1 or 2)
        window_seconds: Time window for this prediction (0, 2, 4, 6, 8, 10)

    Returns:
        Prediction object or None if no prediction possible
    """
    # Get cars for this bank
    bank_cars = [1, 2, 3] if bank == 1 else [4]
    candidates = []
    car_states_snapshot = {}
    scoring_breakdown = {}

    # Snapshot hall calls for this bank (for debugging visibility issues)
    if bank == 2:
        hall_calls_up_snapshot = list(state.bank2_hall_calls_up)
        hall_calls_down_snapshot = list(state.bank2_hall_calls_down)
        active_preds = state.bank2_active_predictions
    else:
        hall_calls_up_snapshot = list(state.hall_calls_up)
        hall_calls_down_snapshot = list(state.hall_calls_down)
        active_preds = state.active_predictions

    # Get previous window's car states for state transition tracking
    # This prevents unrealistic ETA drops when a car transitions stopped → moving
    prev_window_states = {}
    pred_key = (bank, floor, direction)
    if pred_key in learning.pending and window_seconds > 0:
        pending = learning.pending[pred_key]
        prev_window = window_seconds - SNAPSHOT_INTERVAL
        if prev_window in pending.window_predictions:
            prev_window_states = pending.window_predictions[prev_window].car_states

    # ═══════════════════════════════════════════════════════════════════════
    # Detect dispatch responders: cars that started moving after hall call appeared
    # ═══════════════════════════════════════════════════════════════════════
    # At windows 2 and 4, compare current car states to window 0 states.
    # Cars that were stopped (no selections, not parking) at W0 and are now moving
    # were likely dispatched in response to this hall call — even if svc_dir doesn't
    # match call_direction (e.g., car goes UP to reach a DOWN call).
    if window_seconds in (2, 4) and pred_key in learning.pending:
        pending = learning.pending[pred_key]
        w0_pred = pending.window_predictions.get(0)
        if w0_pred and w0_pred.car_states:
            w0_states = w0_pred.car_states
            for car_id in bank_cars:
                if car_id in pending.dispatch_responders:
                    continue  # Already detected
                w0 = w0_states.get(car_id, {})
                current = state.elevators.get(car_id)
                if not current or current.floor is None:
                    continue
                w0_motion = w0.get("motion", "stopped")
                w0_stopped = w0_motion in ("stopped", "door_open", "door_locked", "leveling")
                now_moving = current.motion in ("moving", "brake_release")
                w0_selections = w0.get("selections", [])
                w0_parking = w0.get("is_parking", False)
                if w0_stopped and now_moving and not w0_selections and not w0_parking:
                    pending.dispatch_responders[car_id] = {
                        "window": window_seconds,
                        "prev_floor": w0.get("floor"),
                        "reason": f"stopped at W0 (F{w0.get('floor')}), now moving at W{window_seconds}"
                    }

    for car_id in bank_cars:
        elevator = state.elevators.get(car_id)
        using_cached_state = False

        # If current state is missing, try to use previous window state (suppress 1-cycle gaps)
        if not elevator or elevator.floor is None:
            prev_state = prev_window_states.get(car_id)
            if prev_state and prev_state.get("floor") is not None:
                # Create temporary ElevatorState from previous window
                elevator = ElevatorState(
                    car_id=car_id,
                    floor=prev_state["floor"],
                    motion=prev_state.get("motion", "stopped"),
                    direction=prev_state.get("direction"),
                    door=prev_state.get("door", "closed"),
                    selections=prev_state.get("selections", []),
                    service_direction=prev_state.get("service_direction"),
                    is_parking=prev_state.get("is_parking", False),
                    stop_reason=prev_state.get("stop_reason"),
                )
                using_cached_state = True
            else:
                # No previous state available - record WHY car is excluded for diagnostics
                raw_elevator = state.elevators.get(car_id)
                if not raw_elevator:
                    car_states_snapshot[car_id] = {
                        "excluded": True,
                        "reason": "no_elevator_state",
                    }
                else:
                    # Elevator exists but floor is None - include what we know
                    car_states_snapshot[car_id] = {
                        "excluded": True,
                        "reason": "floor_is_none",
                        "motion": raw_elevator.motion,
                        "is_independent_service": raw_elevator.independent_service,
                        "is_parking": raw_elevator.is_parking,
                        "last_update": raw_elevator.last_update,
                    }
                continue

        # Snapshot state for learning (always include for visibility)
        car_states_snapshot[car_id] = {
            "floor": elevator.floor,
            "motion": elevator.motion,
            "direction": elevator.direction,
            "service_direction": elevator.service_direction,
            "selections": list(elevator.selections),
            "is_parking": elevator.is_parking,
            "door": elevator.door,
            "stop_reason": elevator.stop_reason,
            "is_independent_service": elevator.independent_service,
            "using_cached_state": using_cached_state,
        }

        # Skip scoring for offline or independent service cars
        # They're still in the snapshot for visibility, just not candidates
        # Note: Parking cars ARE scored - calculate_eta applies parking_bound_penalty
        if elevator.motion == "offline":
            continue
        if elevator.independent_service:
            continue

        # Get this car's committed calls with remaining ETAs and staleness weights
        # Returns list of (floor, direction, remaining_eta, weight) tuples
        committed_calls = get_committed_calls_with_remaining_eta(
            car_id, bank, exclude_call=(floor, direction))

        # Get previous window state for this car (for state transition tracking)
        prev_car_state = prev_window_states.get(car_id)

        # Check if this car is a dispatch responder
        is_dispatch_responder = False
        if pred_key in learning.pending:
            is_dispatch_responder = car_id in learning.pending[pred_key].dispatch_responders

        # Score using ETA model
        eta_score, eta_val, eta_bd = score_car_eta(elevator, floor, direction, bank,
                                                   committed_calls=committed_calls,
                                                   prev_window_state=prev_car_state,
                                                   hall_calls_up=hall_calls_up_snapshot,
                                                   hall_calls_down=hall_calls_down_snapshot,
                                                   window_seconds=window_seconds,
                                                   is_dispatch_responder=is_dispatch_responder)
        scoring_breakdown[car_id] = eta_bd

        # Only consider valid candidates (score > -500)
        if eta_score > -500:
            candidates.append((car_id, eta_score, eta_val, eta_bd))

    # Track bypass-excluded cars at window 0 so later windows maintain exclusion
    if window_seconds == 0:
        bypass_excluded = set()
        for car_id in bank_cars:
            bd = scoring_breakdown.get(car_id, {})
            if bd.get("bypass_excluded"):
                bypass_excluded.add(car_id)
        if bypass_excluded and pred_key in learning.pending:
            learning.pending[pred_key].bypass_excluded_cars = bypass_excluded

    if not candidates:
        # No valid candidates - still record the window for debugging
        # This helps diagnose why predictions are missing at certain windows
        if pred_key in learning.pending or window_seconds == 0:
            # Register a "no candidates" window
            learning.register_prediction(
                bank=bank, floor=floor, direction=direction,
                window_seconds=window_seconds,
                predicted_car=None, predicted_eta=None,
                confidence=0.0, reason="no valid candidates",
                car_states=car_states_snapshot, scoring=scoring_breakdown,
                eta_first_car=None, eta_first_eta=None,
                hall_calls_up=hall_calls_up_snapshot, hall_calls_down=hall_calls_down_snapshot
            )
            print(f"Bank{bank} @{window_seconds}s: F{floor} {direction.upper()} - NO VALID CANDIDATES "
                  f"(cars: {list(car_states_snapshot.keys())}, scores: {[(c, s[0]) for c, s in enumerate(scoring_breakdown.items())]})")
        return None

    # ═══════════════════════════════════════════════════════════════════════
    # Enhanced scoring with tie-breaker logic
    # ═══════════════════════════════════════════════════════════════════════
    candidates.sort(key=lambda x: x[1], reverse=True)  # highest score wins

    # ═══════════════════════════════════════════════════════════════════════
    # STICKINESS: Prefer to keep existing prediction unless new winner is
    # significantly better. This prevents "flapping" when scores are close.
    # Uses percentage-based threshold: new winner must be 15% better (in ETA terms)
    # with a minimum of 3 seconds. This scales with distance:
    #   - ETA 10s: need 3s advantage (minimum)
    #   - ETA 30s: need 4.5s advantage (15%)
    #   - ETA 50s: need 7.5s advantage (15%)
    # ═══════════════════════════════════════════════════════════════════════
    STICKINESS_MIN = 3.0      # Minimum seconds advantage needed to switch
    STICKINESS_PCT = 0.15     # Or 15% of current ETA, whichever is larger
    existing_pred = active_preds.get((floor, direction))
    stickiness_applied = False
    stickiness_bypassed = False
    fleet_dispatch_blocked = False

    if existing_pred and window_seconds > 0:
        existing_car = existing_pred.predicted_car
        # Find existing car in candidates
        existing_idx = None
        existing_eta = None
        for i, (car_id, score, eta_val, bd) in enumerate(candidates):
            if car_id == existing_car:
                existing_idx = i
                existing_eta = eta_val
                break

        if existing_idx is not None and existing_idx > 0 and existing_eta is not None:
            # Existing car is not the top scorer - check if top scorer is significantly better
            top_score = candidates[0][1]
            existing_score = candidates[existing_idx][1]
            score_advantage = top_score - existing_score

            # Compare ETAs, not scores — scores include bonuses that dwarf ETA-based thresholds
            top_eta = candidates[0][2]
            eta_advantage = existing_eta - top_eta  # positive = new car faster

            # Bypass stickiness when challenger has a TKE dispatch signal (8D9180).
            # These bonuses mean TKE has visibly committed this car — stickiness
            # protects against our uncertainty, but a dispatch signal removes it.
            top_adjustments = candidates[0][3].get("adjustments", {})
            challenger_dispatch_signal = (
                "dispatch_signal_bonus" in top_adjustments or
                "dispatch_start_bonus" in top_adjustments or
                "committed_svc_dir_bonus" in top_adjustments or
                "dispatch_response_memory" in top_adjustments
            )

            # Fleet dispatch: dispatch_start_bonus and dispatch_response_memory mean
            # car just started moving, but with multiple active hall calls we can't
            # tell which call it's serving (552F28). Don't let an ambiguous dispatch
            # bypass stickiness. dispatch_signal_bonus (at call floor) and
            # committed_svc_dir_bonus (stopped with matching svc_dir) are definitive
            # regardless of fleet.
            has_ambiguous_dispatch = (
                "dispatch_start_bonus" in top_adjustments or
                "dispatch_response_memory" in top_adjustments
            )
            if challenger_dispatch_signal and has_ambiguous_dispatch:
                # Determine svc_dir for fleet check
                if "dispatch_start_bonus" in top_adjustments:
                    top_svc_dir = top_adjustments["dispatch_start_bonus"].get("svc_dir")
                elif "dispatch_response_memory" in top_adjustments:
                    # Use challenger car's current service_direction or travel direction
                    challenger_car_id = candidates[0][0]
                    challenger_state = car_states_snapshot.get(challenger_car_id, {})
                    top_svc_dir = challenger_state.get("service_direction") or challenger_state.get("direction")
                else:
                    top_svc_dir = None

                if top_svc_dir == "up":
                    same_dir_calls = len(hall_calls_up_snapshot)
                elif top_svc_dir == "down":
                    same_dir_calls = len(hall_calls_down_snapshot)
                else:
                    same_dir_calls = len(hall_calls_up_snapshot) + len(hall_calls_down_snapshot)
                if same_dir_calls >= 2:
                    challenger_dispatch_signal = False
                    fleet_dispatch_blocked = True

            # Bypass stickiness when the existing predicted car LOST its dispatch
            # signal (89DCFC). svc_dir dropping from an active direction to none
            # means TKE de-committed the car — stickiness shouldn't protect it.
            existing_lost_commitment = False
            prev_existing_state = prev_window_states.get(existing_car)
            current_existing_state = car_states_snapshot.get(existing_car, {})
            if prev_existing_state:
                prev_svc = prev_existing_state.get("service_direction")
                curr_svc = current_existing_state.get("service_direction")
                if prev_svc in ("up", "down") and (
                    curr_svc in (None, "none") or
                    (curr_svc in ("up", "down") and curr_svc != prev_svc)
                ):
                    existing_lost_commitment = True

            dispatch_signal = challenger_dispatch_signal or existing_lost_commitment

            # Calculate dynamic stickiness threshold based on existing ETA
            stickiness_threshold = max(STICKINESS_MIN, existing_eta * STICKINESS_PCT)

            if eta_advantage < stickiness_threshold:
                if dispatch_signal:
                    # Stickiness would apply but dispatch signal overrides it
                    stickiness_bypassed = True
                else:
                    # Top scorer isn't significantly better - stick with existing prediction
                    # Move existing car to top
                    candidates[0], candidates[existing_idx] = candidates[existing_idx], candidates[0]
                    stickiness_applied = True

    # Check if top candidates are in a "tie" (scores within threshold)
    tie_threshold = _STATIC_DEFAULTS.get("scoring", {}).get("eta_tie_threshold", 3.0)
    tie_broken = False
    tie_reason = None

    if len(candidates) >= 2:
        top_score = candidates[0][1]
        second_score = candidates[1][1]
        score_diff = abs(top_score - second_score)

        if score_diff <= tie_threshold:
            # Scores are close - apply tie-breaker rules
            top_car = candidates[0]
            second_car = candidates[1]

            # Safely get elevator states (could be removed between candidate selection and here)
            top_elev = state.elevators.get(top_car[0])
            second_elev = state.elevators.get(second_car[0])

            # Tie-breaker 1: Prefer car slowing/leveling at or near call floor
            # This is the strongest signal - car is actively arriving to serve
            if top_elev and second_elev:
                def arriving_score(elev):
                    """Score how 'arriving' a car is: higher = more clearly arriving"""
                    if elev.motion == "leveling" and elev.floor == floor:
                        return 3  # At call floor, leveling
                    if elev.motion == "slowing" and abs(elev.floor - floor) <= 2:
                        return 2  # Slowing within 2 floors
                    if elev.motion == "leveling" and abs(elev.floor - floor) <= 2:
                        return 2  # Leveling within 2 floors
                    return 0

                top_arriving = arriving_score(top_elev)
                second_arriving = arriving_score(second_elev)
                if second_arriving > top_arriving:
                    candidates[0], candidates[1] = candidates[1], candidates[0]
                    tie_broken = True
                    tie_reason = f"arriving at floor ({second_elev.motion} F{second_elev.floor})"
                elif top_arriving > second_arriving:
                    tie_broken = True  # Keep top, but mark as tie-broken
                    tie_reason = f"arriving at floor ({top_elev.motion} F{top_elev.floor})"

            # Tie-breaker 2: Prefer car with fewer selections (less loaded)
            # BUT: Don't swap when ETA winner has meaningful ETA advantage
            if not tie_broken and top_elev and second_elev:
                top_sels = len(top_elev.selections)
                second_sels = len(second_elev.selections)
                if top_sels != second_sels:
                    if second_sels < top_sels:
                        # Before swapping, check if this would override a legitimate ETA advantage
                        # Get breakdowns and ETAs for both cars
                        top_breakdown = candidates[0][3] if len(candidates[0]) > 3 else {}
                        second_breakdown = candidates[1][3] if len(candidates[1]) > 3 else {}
                        top_eta = candidates[0][2] if len(candidates[0]) > 2 else None
                        second_eta = candidates[1][2] if len(candidates[1]) > 2 else None

                        # Check 1: ETA difference too large to be a real tie
                        # Score diff may be small due to load penalty, but ETA diff shows real advantage
                        eta_diff_threshold = 4.0  # seconds
                        eta_diff = abs(top_eta - second_eta) if top_eta and second_eta else 0
                        eta_diff_too_large = eta_diff > eta_diff_threshold

                        # Check 2: ETA winner has direct approach, challenger has current_stop
                        top_moving_toward = top_elev.motion in ("moving", "slowing")
                        top_no_stops = top_breakdown.get("stops", {}).get("total_stops", 0) == 0
                        top_no_current_stop = "current_stop" not in top_breakdown
                        top_direct_approach = top_moving_toward and top_no_stops and top_no_current_stop
                        second_has_current_stop = "current_stop" in second_breakdown

                        # Skip tie-breaker if ETA winner has clear advantage
                        if eta_diff_too_large:
                            # Don't swap - ETA difference is meaningful (>4s), not a statistical tie
                            pass
                        elif top_direct_approach and second_has_current_stop:
                            # Don't swap - ETA winner has direct path, challenger has guaranteed delay
                            pass
                        else:
                            # Normal tie-breaker: swap to car with fewer selections
                            candidates[0], candidates[1] = candidates[1], candidates[0]
                            tie_broken = True
                            tie_reason = f"fewer selections ({second_sels} vs {top_sels})"

                # Tie-breaker 3: If still tied, prefer car already moving
                if not tie_broken:
                    top_motion = top_elev.motion
                    second_motion = second_elev.motion
                    top_moving = top_motion in ("moving", "slowing")
                    second_moving = second_motion in ("moving", "slowing")
                    if second_moving and not top_moving:
                        candidates[0], candidates[1] = candidates[1], candidates[0]
                        tie_broken = True
                        tie_reason = "already moving vs idle"

            # Tie-breaker 4: If lobby UP call, prefer first in parking queue
            if not tie_broken and floor == 1 and direction == "up":
                parking_q = state.parking_queue.get(bank, [])
                if len(parking_q) >= 2:
                    top_in_q = top_car[0] in parking_q
                    second_in_q = second_car[0] in parking_q
                    if top_in_q and second_in_q:
                        top_pos = parking_q.index(top_car[0])
                        second_pos = parking_q.index(second_car[0])
                        if second_pos < top_pos:
                            candidates[0], candidates[1] = candidates[1], candidates[0]
                            tie_broken = True
                            tie_reason = f"parking queue position ({second_pos+1} vs {top_pos+1})"

            # Note: Removed "prefer lowest car number" tie-breaker.
            # It was overriding ETA winner even when one car was clearly serving
            # (e.g., Car 2 slowing at F1 but Car 1 picked due to lower number).

    eta_first_car = candidates[0][0]
    eta_first_eta = candidates[0][2]

    # ═══════════════════════════════════════════════════════════════════════
    # Published prediction: Enhanced ETA
    # ═══════════════════════════════════════════════════════════════════════
    best_car = eta_first_car
    eta = eta_first_eta if eta_first_eta is not None else 0
    breakdown = candidates[0][3]
    best_score = candidates[0][1]

    # Add tie-breaker info to breakdown
    if tie_broken:
        breakdown["tie_breaker"] = {
            "applied": True,
            "reason": tie_reason,
            "score_diff": round(score_diff, 1)
        }

    # Add stickiness info to breakdown
    if stickiness_applied:
        stickiness_info = {
            "applied": True,
            "kept_car": existing_car,
            "would_be_car": candidates[1][0] if len(candidates) > 1 else None,
            "eta_advantage": round(eta_advantage, 1),
            "score_advantage": round(score_advantage, 1),
            "threshold": stickiness_threshold,
            "reason": f"kept Car{existing_car} (ETA advantage {eta_advantage:.1f}s < {stickiness_threshold:.1f}s)"
        }
        if fleet_dispatch_blocked:
            if "dispatch_start_bonus" in top_adjustments:
                top_svc_dir_log = top_adjustments["dispatch_start_bonus"].get("svc_dir")
            else:
                challenger_car_id_log = candidates[0][0] if candidates else None
                challenger_state_log = car_states_snapshot.get(challenger_car_id_log, {}) if challenger_car_id_log else {}
                top_svc_dir_log = challenger_state_log.get("service_direction") or challenger_state_log.get("direction")
            stickiness_info["fleet_dispatch"] = {
                "blocked": True,
                "svc_dir": top_svc_dir_log,
                "same_dir_calls": len(hall_calls_up_snapshot) if top_svc_dir_log == "up" else len(hall_calls_down_snapshot) if top_svc_dir_log == "down" else len(hall_calls_up_snapshot) + len(hall_calls_down_snapshot),
                "total_hall_calls": len(hall_calls_up_snapshot) + len(hall_calls_down_snapshot),
                "reason": "dispatch signal ambiguous with multiple same-direction hall calls"
            }
        breakdown["stickiness"] = stickiness_info
    elif stickiness_bypassed:
        if existing_lost_commitment:
            bypass_reason = "commitment_lost"
            bypass_detail = f"Car{existing_car} lost svc_dir (de-committed)"
        else:
            bypass_reason = "dispatch_signal"
            bypass_detail = f"Car{candidates[0][0]} has dispatch signal"
        breakdown["stickiness"] = {
            "applied": False,
            "bypassed_by": bypass_reason,
            "would_have_kept": existing_car,
            "eta_advantage": round(eta_advantage, 1),
            "reason": f"bypassed: {bypass_detail}"
        }

    # ═══════════════════════════════════════════════════════════════════════
    # Override Check: Car slowing at floor with matching service_direction
    # ═══════════════════════════════════════════════════════════════════════
    pred_key = (bank, floor, direction)
    override_triggered_now = False
    override_reason_set = False
    if pred_key in learning.pending:
        pending = learning.pending[pred_key]
        if pending.override_triggered:
            # Override already active - lock to override car
            best_car = pending.override_car
            # Find ETA for override car
            for car_id, score, c_eta, c_breakdown in candidates:
                if car_id == best_car:
                    eta = c_eta
                    breakdown = c_breakdown
                    break
            reason = f"[OVERRIDE] slowing at F{floor}, serving {direction}"
            override_reason_set = True
        else:
            # Check if override should trigger now (only for slowing - definitive signal)
            override_car = check_slowing_override(floor, direction, car_states_snapshot, best_car)
            # Only trigger override if a DIFFERENT car is serving than predicted
            if override_car and override_car != best_car:
                # Trigger override - prediction was wrong!
                pending.override_triggered = True
                pending.override_car = override_car
                pending.override_window = window_seconds
                pending.pre_override_car = best_car
                override_triggered_now = True
                print(f"  [OVERRIDE] F{floor} {direction.upper()}: Car{best_car} -> Car{override_car} (at floor, serving)")
                # Switch to override car
                best_car = override_car
                for car_id, score, c_eta, c_breakdown in candidates:
                    if car_id == best_car:
                        eta = c_eta
                        breakdown = c_breakdown
                        break
                reason = f"[OVERRIDE] Car{override_car} slowing at F{floor}, serving {direction}"
                override_reason_set = True

    # Calculate confidence using explicit 100% certainty rules
    car_state = car_states_snapshot.get(best_car, {})
    second_best_eta = candidates[1][2] if len(candidates) > 1 else None

    confidence, confidence_reason = calculate_confidence(
        predicted_car=best_car,
        car_state=car_state,
        call_floor=floor,
        call_direction=direction,
        bank=bank,
        all_car_states=car_states_snapshot,
        hall_calls_up=hall_calls_up_snapshot,
        hall_calls_down=hall_calls_down_snapshot,
        best_eta=eta,
        second_best_eta=second_best_eta
    )

    # Instability penalty: reduce confidence when prediction has flapped between cars
    if confidence < 1.0 and pred_key in learning.pending and window_seconds > 0:
        pending = learning.pending[pred_key]
        car_changes = count_car_changes(pending.window_predictions)
        if car_changes >= 2:  # 1 change is normal, penalize at 2+
            penalty = min(0.30, (car_changes - 1) * 0.05)
            confidence = max(0.50, confidence - penalty)
            confidence_reason = f"{confidence_reason} (instability: {car_changes} changes, -{penalty:.2f})"

    # Add confidence breakdown to scoring
    if best_car in scoring_breakdown:
        scoring_breakdown[best_car]["confidence"] = confidence
        scoring_breakdown[best_car]["confidence_reason"] = confidence_reason

    now = time.time()

    # Generate reason for this prediction (skip if override already set a reason)
    if not override_reason_set:
        car_state = car_states_snapshot.get(best_car, {})
        reason = generate_prediction_reason(
            breakdown,
            car_floor=car_state.get("floor", 0),
            call_floor=floor,
            car_motion=car_state.get("motion", "stopped")
        )

    # Register prediction at this window (tracks if prediction changed)
    prediction_changed = learning.register_prediction(
        bank=bank, floor=floor, direction=direction,
        window_seconds=window_seconds,
        predicted_car=best_car, predicted_eta=eta,
        confidence=confidence, reason=reason,
        car_states=car_states_snapshot, scoring=scoring_breakdown,
        eta_first_car=eta_first_car, eta_first_eta=eta_first_eta,
        hall_calls_up=hall_calls_up_snapshot, hall_calls_down=hall_calls_down_snapshot
    )

    # Store method predictions - initial (0s only) and final (every update)
    if pred_key in learning.pending:
        pending_pred = learning.pending[pred_key]
        if window_seconds == 0:
            pending_pred.eta_first_initial = eta_first_car
        pending_pred.eta_first_final = eta_first_car
        pending_pred.published_method = "eta_first"
        pending_pred.eta_first_by_window[window_seconds] = eta_first_car

        # ML prediction tracking (if available)
        if ml_predictor and ml_predictor.model is not None:
            # Build snapshot dict for ML (keyed by car_id as string)
            ml_snapshot = {str(k): v for k, v in car_states_snapshot.items()
                          if not v.get("excluded")}
            other_calls = {
                "up": hall_calls_up_snapshot,
                "down": hall_calls_down_snapshot
            }
            ml_result = ml_predictor.predict(
                snapshot=ml_snapshot,
                call_floor=floor,
                call_direction=direction,
                call_age=window_seconds,
                other_hall_calls=other_calls,
                bank=bank,
                timestamp=time.time()
            )
            if ml_result:
                ml_car, ml_conf = ml_result
                if window_seconds == 0:
                    pending_pred.ml_initial = ml_car
                pending_pred.ml_final = ml_car
                pending_pred.ml_by_window[window_seconds] = ml_car
                pending_pred.ml_confidence_by_window[window_seconds] = ml_conf

    # Only log/publish if this is a new prediction or it changed
    if prediction_changed or window_seconds == 0:
        return Prediction(
            floor=floor,
            direction=direction,
            predicted_car=best_car,
            eta_seconds=eta,
            confidence=confidence,
            timestamp=now,
            reason=reason,
            window=window_seconds
        )

    return None  # Prediction unchanged, no need to publish


def schedule_window_predictions(bank: int, floor: int, direction: str):
    """Schedule predictions at all time windows for a new hall call."""
    now = time.time()
    key = (bank, floor, direction)

    # Schedule initial windows (0s runs immediately, others are scheduled)
    # Additional windows will be added dynamically until hall call is served
    state.scheduled_windows[key] = {"start_time": now}
    for window in PREDICTION_WINDOWS:
        state.scheduled_windows[key][window] = now + window


def run_predictions() -> Tuple[List[Prediction], List[Prediction]]:
    """Run predictions for all active hall calls, including scheduled windows.

    Returns:
        (bank1_predictions, bank2_predictions) - complete active predictions for each bank
    """
    now = time.time()
    MAX_DEBOUNCE_SECONDS = 30  # Max time to track (cleanup stale entries)

    def is_recently_served(bank: int, floor: int, direction: str) -> bool:
        """Check if this hall call was recently served and door still open.

        Allow new prediction once:
        - The serving car's door has closed, OR
        - The serving car has moved away from the floor
        """
        served_dict = state.bank1_served_by_car if bank == 1 else state.bank2_served_by_car
        served_key = (floor, direction)
        if served_key in served_dict:
            serving_car, served_time = served_dict[served_key]

            # Clear stale entries (>30s old)
            if now - served_time > MAX_DEBOUNCE_SECONDS:
                del served_dict[served_key]
                return False

            # Check if serving car's door has closed or car moved away
            elevator = state.elevators.get(serving_car)
            if elevator:
                door_closed = elevator.door in ("closed", "unknown")
                moved_away = elevator.floor != floor

                if door_closed or moved_away:
                    # Door closed or car left - allow new hall call
                    del served_dict[served_key]
                    return False

            # Door still open at floor - debounce
            return True
        return False

    # Check for new hall calls and schedule their windows
    # Bank 1
    for floor in state.hall_calls_up:
        key = (1, floor, "up")
        if key not in state.scheduled_windows:
            if is_recently_served(1, floor, "up"):
                continue  # Skip - same hall call re-pressed
            schedule_window_predictions(1, floor, "up")

    for floor in state.hall_calls_down:
        key = (1, floor, "down")
        if key not in state.scheduled_windows:
            if is_recently_served(1, floor, "down"):
                continue  # Skip - same hall call re-pressed
            schedule_window_predictions(1, floor, "down")

    # Bank 2
    for floor in state.bank2_hall_calls_up:
        key = (2, floor, "up")
        if key not in state.scheduled_windows:
            if is_recently_served(2, floor, "up"):
                continue  # Skip - same hall call re-pressed
            schedule_window_predictions(2, floor, "up")

    for floor in state.bank2_hall_calls_down:
        key = (2, floor, "down")
        if key not in state.scheduled_windows:
            if is_recently_served(2, floor, "down"):
                continue  # Skip - same hall call re-pressed
            schedule_window_predictions(2, floor, "down")

    # Track which banks had predictions this iteration (for batched global reassignment)
    banks_needing_reassignment = set()

    # Process all scheduled window predictions that are due
    for key, windows in list(state.scheduled_windows.items()):
        bank, floor, direction = key
        start_time = windows.get("start_time", now)

        # Skip if hall call no longer active (bank-aware)
        if bank == 1:
            if direction == "up" and floor not in state.hall_calls_up:
                state.scheduled_windows.pop(key, None)
                continue
            elif direction == "down" and floor not in state.hall_calls_down:
                state.scheduled_windows.pop(key, None)
                continue
        elif bank == 2:
            if direction == "up" and floor not in state.bank2_hall_calls_up:
                state.scheduled_windows.pop(key, None)
                continue
            elif direction == "down" and floor not in state.bank2_hall_calls_down:
                state.scheduled_windows.pop(key, None)
                continue

        # Track max window processed this iteration for scheduling next
        max_window_processed = -1

        # Check each scheduled window (skip metadata keys)
        for window, scheduled_time in list(windows.items()):
            if window == "start_time":
                continue
            if now >= scheduled_time:
                # Run prediction at this window
                pred = predict_dispatch(floor, direction, bank=bank, window_seconds=window)
                if pred:
                    # Check if this is a new prediction (window 0) or update
                    is_new_prediction = window == 0
                    old_car = None

                    if bank == 1:
                        old_pred = state.active_predictions.get((floor, direction))
                        if old_pred:
                            old_car = old_pred.predicted_car
                        state.active_predictions[(floor, direction)] = pred
                    else:
                        old_pred = state.bank2_active_predictions.get((floor, direction))
                        if old_pred:
                            old_car = old_pred.predicted_car
                        state.bank2_active_predictions[(floor, direction)] = pred

                    # Track anticipated passenger when prediction is first made
                    if is_new_prediction:
                        assign_passenger_to_car(pred.predicted_car, floor, direction)
                    elif old_car and old_car != pred.predicted_car:
                        # Prediction changed cars - reassign passenger
                        reassign_passenger(old_car, pred.predicted_car, floor, direction)

                    print(f"Bank{bank} Prediction @{window}s: Floor {floor} {direction.upper()} -> Car {pred.predicted_car} "
                          f"(ETA: {pred.eta_seconds:.0f}s, confidence: {pred.confidence:.0%}) [{pred.reason}]")

                    # Mark bank for global re-evaluation at every window where
                    # the per-call prediction changed. Stickiness in
                    # reassign_all_predictions protects against flapping; the
                    # cost (greedy O(N²) over a few calls) is negligible.
                    # Earlier this was gated on window <= 4 with the rationale
                    # "let predictions stabilize", but that left a gap: when
                    # all active calls are at window 6+ and no new calls have
                    # come in, the predictor can drift away from TKE's actual
                    # decisions if a car gets silently re-tasked. Re-evaluating
                    # at every window catches that.
                    banks_needing_reassignment.add(bank)

                else:
                    # Prediction unchanged — update window on stored prediction
                    # so MQTT consumers see the latest window
                    active = state.active_predictions if bank == 1 else state.bank2_active_predictions
                    stored = active.get((floor, direction))
                    if stored:
                        stored.window = window

                # Remove this window from schedule (it's been run)
                windows.pop(window, None)
                max_window_processed = max(max_window_processed, window)

        # Schedule next window - keep running until hall call served (cleanup handles completion)
        if max_window_processed >= 0:
            next_window = max_window_processed + SNAPSHOT_INTERVAL
            # Only schedule if not already scheduled
            if next_window not in windows:
                windows[next_window] = start_time + next_window

        # Clean up empty window schedules (only start_time left)
        if len(windows) <= 1:  # Only "start_time" remains
            state.scheduled_windows.pop(key, None)

    # Global re-evaluation: After all predictions this iteration, run reassignment
    # This ensures simultaneous hall calls (e.g., F25 DOWN + F39 DOWN arriving together)
    # are all in active_predictions before greedy assignment optimizes
    for bank in banks_needing_reassignment:
        active_preds = state.active_predictions if bank == 1 else state.bank2_active_predictions
        if len(active_preds) > 1:  # Only if multiple predictions exist
            reassignments = reassign_all_predictions(bank)
            for (r_floor, r_dir), new_car in reassignments.items():
                r_pred = active_preds.get((r_floor, r_dir))
                if r_pred:
                    old_car = r_pred.predicted_car
                    elevator = state.elevators.get(new_car)
                    # Verify car is still available (not offline/independent)
                    if elevator and elevator.motion != "offline" and not elevator.independent_service:
                        # Update the prediction with new car
                        new_eta = calculate_eta(elevator, r_floor, r_dir, bank)
                        if new_eta is not None:
                            r_pred.predicted_car = new_car
                            r_pred.eta_seconds = new_eta
                            r_pred.timestamp = time.time()
                            r_pred.reason = f"[REASSIGNED] Car{old_car}→Car{new_car} (global opt)"
                            print(f"  [REASSIGN] F{r_floor} {r_dir.upper()}: Car{old_car} -> Car{new_car}")

                            # Sync reassignment to learning.pending so commitment
                            # tracking sees the new car immediately
                            pending_key = (bank, r_floor, r_dir)
                            pending = learning.pending.get(pending_key)
                            if pending and pending.window_predictions:
                                latest_win = max(pending.window_predictions.keys())
                                wp = pending.window_predictions[latest_win]
                                wp.predicted_car = new_car
                                wp.predicted_eta = new_eta
                                wp.reason = r_pred.reason

                            # Move anticipated passenger to new car
                            reassign_passenger(old_car, new_car, r_floor, r_dir)

    # Clean up predictions for cleared hall calls - Bank 1
    keys_to_remove = []
    for key in state.active_predictions:
        floor, direction = key
        if direction == "up" and floor not in state.hall_calls_up:
            keys_to_remove.append(key)
        elif direction == "down" and floor not in state.hall_calls_down:
            keys_to_remove.append(key)
    for key in keys_to_remove:
        del state.active_predictions[key]

    # Clean up predictions for cleared hall calls - Bank 2
    keys_to_remove = []
    for key in state.bank2_active_predictions:
        floor, direction = key
        if direction == "up" and floor not in state.bank2_hall_calls_up:
            keys_to_remove.append(key)
        elif direction == "down" and floor not in state.bank2_hall_calls_down:
            keys_to_remove.append(key)
    for key in keys_to_remove:
        del state.bank2_active_predictions[key]

    # Return ALL active predictions for each bank
    return list(state.active_predictions.values()), list(state.bank2_active_predictions.values())


def refresh_etas(client=None) -> Tuple[List[Prediction], List[Prediction]]:
    """
    Recalculate ETAs for all active predictions.
    Detect and alert on significant ETA increases with reasons.

    Returns:
        (bank1_updates, bank2_updates) - predictions where ETA changed significantly
    """
    ETA_CHANGE_THRESHOLD = 3.0  # Only publish if ETA changed by more than 3 seconds

    bank1_updates = []
    bank2_updates = []

    # Bank 1: recalculate ETAs and confidence for active predictions
    bank1_car_states = get_car_states_snapshot(bank=1)
    bank1_hall_up = list(state.hall_calls_up)
    bank1_hall_down = list(state.hall_calls_down)

    for key, pred in list(state.active_predictions.items()):
        floor, direction = key
        car_id = pred.predicted_car
        elevator = state.elevators.get(car_id)

        if not elevator or elevator.floor is None:
            continue

        # Get committed calls for this car (excluding this call)
        committed_calls = get_committed_calls_with_remaining_eta(car_id, bank=1, exclude_call=key)

        new_eta = calculate_eta(elevator, floor, direction, bank=1, committed_calls=committed_calls)
        if new_eta is None:
            continue

        # Recalculate confidence
        car_state = bank1_car_states.get(car_id, {})
        # Find second-best ETA for confidence calculation
        second_best_eta = None
        for other_car_id in [1, 2, 3]:
            if other_car_id == car_id:
                continue
            other_elev = state.elevators.get(other_car_id)
            if other_elev and other_elev.floor is not None:
                other_eta = calculate_eta(other_elev, floor, direction, bank=1)
                if other_eta is not None:
                    if second_best_eta is None or other_eta < second_best_eta:
                        second_best_eta = other_eta

        new_confidence, _ = calculate_confidence(
            predicted_car=car_id,
            car_state=car_state,
            call_floor=floor,
            call_direction=direction,
            bank=1,
            all_car_states=bank1_car_states,
            hall_calls_up=bank1_hall_up,
            hall_calls_down=bank1_hall_down,
            best_eta=new_eta,
            second_best_eta=second_best_eta
        )
        old_confidence = pred.confidence
        pred.confidence = new_confidence

        # Check if ETA changed significantly
        old_eta = pred.eta_seconds
        eta_delta = new_eta - old_eta

        # Detect reason for ETA increase and publish alert
        if eta_delta >= ETA_CHANGE_THRESHOLD and client:
            reason = detect_eta_jump_reason(car_id, elevator)
            if reason:
                alert_type, alert_floor, message = reason
                # Only alert if not already alerting for same condition
                existing = state.car_alerts.get(car_id)
                if not existing or existing.get("type") != alert_type or existing.get("floor") != alert_floor:
                    publish_car_alert(client, car_id, alert_type, alert_floor, message)

        confidence_changed = new_confidence != old_confidence
        if abs(eta_delta) >= ETA_CHANGE_THRESHOLD or confidence_changed:
            # Update the prediction
            pred.eta_seconds = new_eta
            pred.timestamp = time.time()
            if pred not in bank1_updates:
                bank1_updates.append(pred)

    # Bank 2: recalculate ETAs and confidence for active predictions
    bank2_car_states = get_car_states_snapshot(bank=2)

    for key, pred in list(state.bank2_active_predictions.items()):
        floor, direction = key
        elevator = state.elevators[4]

        if elevator.floor is None:
            continue

        # Get committed calls for this car (excluding this call)
        committed_calls = get_committed_calls_with_remaining_eta(4, bank=2, exclude_call=key)

        new_eta = calculate_eta(elevator, floor, direction, bank=2, committed_calls=committed_calls)
        if new_eta is None:
            continue

        # Recalculate confidence (Bank 2 is always 100% - single car)
        new_confidence, _ = calculate_confidence(
            predicted_car=4,
            car_state=bank2_car_states.get(4, {}),
            call_floor=floor,
            call_direction=direction,
            bank=2,
            all_car_states=bank2_car_states,
            hall_calls_up=list(state.bank2_hall_calls_up),
            hall_calls_down=list(state.bank2_hall_calls_down),
            best_eta=new_eta,
            second_best_eta=None
        )
        old_confidence = pred.confidence
        pred.confidence = new_confidence

        # Check if ETA changed significantly
        old_eta = pred.eta_seconds
        eta_delta = new_eta - old_eta

        # Detect reason for ETA increase and publish alert
        if eta_delta >= ETA_CHANGE_THRESHOLD and client:
            reason = detect_eta_jump_reason(4, elevator)
            if reason:
                alert_type, alert_floor, message = reason
                existing = state.car_alerts.get(4)
                if not existing or existing.get("type") != alert_type or existing.get("floor") != alert_floor:
                    publish_car_alert(client, 4, alert_type, alert_floor, message)

        confidence_changed = new_confidence != old_confidence
        if abs(eta_delta) >= ETA_CHANGE_THRESHOLD or confidence_changed:
            # Update the prediction
            pred.eta_seconds = new_eta
            pred.timestamp = time.time()
            if pred not in bank2_updates:
                bank2_updates.append(pred)

    # Check for alert clearing conditions
    if client:
        for car_id in list(state.car_alerts.keys()):
            alert = state.car_alerts[car_id]
            elevator = state.elevators.get(car_id)
            if elevator and should_clear_alert(alert, elevator):
                clear_car_alert(client, car_id)

    # Check for door_held alerts independently of ETA changes
    # (door held open causes ETA to stay flat, not jump - so we need a separate check)
    if client:
        for car_id, elevator in state.elevators.items():
            # Skip if already alerting for this car
            if car_id in state.car_alerts:
                continue
            # Check if door held open longer than expected
            if elevator.door == "open" and elevator.door_opened_at:
                avg_dwell = timing_loader.get_dwell_time_for_car(car_id, elevator.floor)
                elapsed = time.time() - elevator.door_opened_at
                # Alert if dwell exceeds threshold (2.5x average or +15s, whichever is higher)
                # Conservative to avoid alert fatigue - only fires on truly unusual stops (~P90+)
                threshold = max(avg_dwell * 2.5, avg_dwell + 15.0)
                if elapsed > threshold:
                    publish_car_alert(client, car_id, "door_held", elevator.floor,
                                      f"Delay: Door held on Floor {elevator.floor}")

    # Check for "waiting" alerts - car stopped for hall call, door closed, no selections
    # Only alert if stop_reason is hall_call (passenger boarded but hasn't pressed button)
    # Don't alert when car is just idle after completing a delivery (selection stop or no stop_reason)
    if client:
        for car_id, elevator in state.elevators.items():
            # Skip if already alerting for this car
            if car_id in state.car_alerts:
                continue
            # Check if waiting longer than threshold (15 seconds)
            if elevator.waiting_since:
                stop_reason = elevator.stop_reason or {}
                elapsed = time.time() - elevator.waiting_since
                if elapsed >= 15.0 and stop_reason.get("type") == "hall_call":
                    publish_car_alert(client, car_id, "waiting", elevator.floor,
                                      f"Delay: Waiting on Floor {elevator.floor}")

    # Check for path changes that add delay (new selection or hall call)
    # Only alert when the projected path changes, not on every intermediate stop
    if not hasattr(state, '_prev_hall_calls'):
        state._prev_hall_calls = {'up': set(), 'down': set()}

    if client:
        # Get current hall calls
        curr_halls_up = set(state.hall_calls_up)
        curr_halls_down = set(state.hall_calls_down)

        for car_id, elevator in state.elevators.items():
            # Skip if already alerting for this car
            if car_id in state.car_alerts:
                continue

            # Find active prediction for this car
            car_prediction = None
            pred_floor = None
            pred_dir = None
            for (pf, pd), pred in state.active_predictions.items():
                if pred.predicted_car == car_id:
                    car_prediction = pred
                    pred_floor = pf
                    pred_dir = pd
                    break

            if not car_prediction:
                continue

            # Check for NEW selections that add delay
            curr_sels = set(elevator.selections) if elevator.selections else set()
            prev_sels = state.prev_selections.get(car_id, set())
            new_sels = curr_sels - prev_sels

            for new_floor in new_sels:
                # Check if this new selection is BEFORE the predicted target (adds delay)
                if _is_stop_before_target(elevator, new_floor, pred_floor, pred_dir):
                    publish_car_alert(client, car_id, "delay_stop", new_floor,
                                      f"Delay: New stop on Floor {new_floor}")
                    break

            # Check for NEW hall calls in service direction that add delay
            if car_id not in state.car_alerts:  # Don't double-alert
                svc_dir = elevator.service_direction
                if svc_dir == "up":
                    new_halls = curr_halls_up - state._prev_hall_calls['up']
                    for new_floor in new_halls:
                        if _is_stop_before_target(elevator, new_floor, pred_floor, pred_dir):
                            publish_car_alert(client, car_id, "delay_stop", new_floor,
                                              f"Delay: New hall call on Floor {new_floor}")
                            break
                elif svc_dir == "down":
                    new_halls = curr_halls_down - state._prev_hall_calls['down']
                    for new_floor in new_halls:
                        if _is_stop_before_target(elevator, new_floor, pred_floor, pred_dir):
                            publish_car_alert(client, car_id, "delay_stop", new_floor,
                                              f"Delay: New hall call on Floor {new_floor}")
                            break

        # Update previous hall calls
        state._prev_hall_calls['up'] = curr_halls_up
        state._prev_hall_calls['down'] = curr_halls_down

    # Update prev_selections for tracking new stops
    for car_id, elevator in state.elevators.items():
        state.prev_selections[car_id] = set(elevator.selections) if elevator.selections else set()

    return bank1_updates, bank2_updates


def handle_serving_refinement(car_id: int, serving_dir: str) -> List[Prediction]:
    """
    Refine predictions when a SERVING event is detected.

    When a car's service_direction changes from "none" to "up"/"down",
    it indicates the car is now committed to serving that direction.
    This is a strong signal for prediction refinement.

    Returns list of refined predictions.
    """
    now = time.time()
    elevator = state.elevators.get(car_id)
    if not elevator or elevator.floor is None:
        return []

    refined = []
    bank = 2 if car_id == 4 else 1

    # Find pending hall calls in the serving direction (use correct bank)
    if bank == 2:
        hall_calls = state.bank2_hall_calls_up if serving_dir == "up" else state.bank2_hall_calls_down
        active_preds = state.bank2_active_predictions
        timestamps = state.bank2_hall_call_timestamps
    else:
        hall_calls = state.hall_calls_up if serving_dir == "up" else state.hall_calls_down
        active_preds = state.active_predictions
        timestamps = state.hall_call_timestamps

    for call_floor in hall_calls:
        key = (call_floor, serving_dir)
        if key not in active_preds:
            continue

        current_pred = active_preds[key]

        # Check if this car can serve this call
        can_serve = False
        if serving_dir == "up" and elevator.floor <= call_floor:
            can_serve = True
        elif serving_dir == "down" and elevator.floor >= call_floor:
            can_serve = True

        if not can_serve:
            continue

        # Check motion state - car should be actively moving toward the call
        # For cars at the call floor, allow door_locked
        if elevator.floor == call_floor:
            if elevator.motion not in ("door_locked", "brake_release", "moving"):
                continue
        else:
            # Don't allow "slowing" - car is stopping at its current destination,
            # not moving toward the hall call (caused 387F9F flicker)
            if elevator.motion not in ("brake_release", "moving"):
                continue

        # Check call is recent (within 15 seconds)
        call_time = timestamps.get(key)
        if call_time and (now - call_time) > 15:
            continue

        # Check if prediction needs updating
        if current_pred.predicted_car != car_id:
            old_car = current_pred.predicted_car
            old_conf = current_pred.confidence

            # Calculate new ETA from current position
            distance = abs(call_floor - elevator.floor)
            new_eta = distance * timing_loader.get_travel_time_for_distance(car_id, distance) + 5.0

            # Create refined prediction with high confidence
            new_pred = Prediction(
                floor=call_floor,
                direction=serving_dir,
                predicted_car=car_id,
                eta_seconds=new_eta,
                confidence=0.95,  # High confidence from SERVING event
                timestamp=now
            )

            active_preds[key] = new_pred
            refined.append(new_pred)

            print(f"  -> REFINED: F{call_floor} {serving_dir.upper()}: "
                  f"Car{old_car} -> Car{car_id} (conf {old_conf:.0%} -> 95%)")

        else:
            # Same car predicted - boost confidence
            if current_pred.confidence < 0.9:
                current_pred.confidence = 0.95
                refined.append(current_pred)
                print(f"  -> CONFIRMED: F{call_floor} {serving_dir.upper()}: "
                      f"Car{car_id} (conf -> 95%)")

        # Only refine one call per serving event
        break

    return refined


# ═══════════════════════════════════════════════════════════════════════════
# MQTT Handlers
# ═══════════════════════════════════════════════════════════════════════════

# Track reconnection state to detect stale retained messages
_mqtt_connection_state = {
    "first_connect": True,
    "last_disconnect_time": None,
}

# Max age for hall call messages to be considered fresh (seconds)
HALL_CALL_MAX_AGE = 10.0


def on_disconnect(client, userdata, rc):
    """MQTT disconnect callback."""
    _mqtt_connection_state["last_disconnect_time"] = time.time()
    if rc != 0:
        print(f"Disconnected from MQTT broker unexpectedly (rc={rc})")
    else:
        print("Disconnected from MQTT broker")


def on_connect(client, userdata, flags, rc):
    """MQTT connection callback."""
    if rc == 0:
        is_reconnect = not _mqtt_connection_state["first_connect"]
        _mqtt_connection_state["first_connect"] = False

        if is_reconnect:
            print(f"Reconnected to MQTT broker at {MQTT_BROKER}:{MQTT_PORT}")
            # Clear hall call state so retained messages sync properly
            # This prevents stale floors appearing as "new"
            state.hall_calls_up = []
            state.hall_calls_down = []
            state.bank2_hall_calls_up = []
            state.bank2_hall_calls_down = []
            print("  Cleared hall call state for fresh sync")
        else:
            print(f"Connected to MQTT broker at {MQTT_BROKER}:{MQTT_PORT}")

        # Subscribe to all elevator status
        client.subscribe("elevator/car1/status")
        client.subscribe("elevator/car2/status")
        client.subscribe("elevator/car3/status")
        client.subscribe("elevator/car4/status")

        # Subscribe to all floor selections
        client.subscribe("elevator/car1/selections")
        client.subscribe("elevator/car2/selections")
        client.subscribe("elevator/car3/selections")
        client.subscribe("elevator/car4/selections")

        # Subscribe to bank 1 hall calls
        client.subscribe("elevator/bank1/halls/up")
        client.subscribe("elevator/bank1/halls/down")
        client.subscribe("elevator/bank1/halls/served")
        client.subscribe("elevator/bank1/halls/pending")

        # Subscribe to bank 2 hall calls
        client.subscribe("elevator/bank2/halls/up")
        client.subscribe("elevator/bank2/halls/down")
        client.subscribe("elevator/bank2/halls/served")
        client.subscribe("elevator/bank2/halls/pending")

        # Clear any stale car alerts from previous runs (retained messages)
        for car_id in [1, 2, 3, 4]:
            client.publish(f"elevator/car{car_id}/alert", "", retain=True)

        print("Subscribed to Bank 1 and Bank 2 topics")
    else:
        print(f"Failed to connect to MQTT broker. Return code: {rc}", file=sys.stderr)
        sys.exit(1)


def on_message(client, userdata, msg):
    """MQTT message callback."""
    try:
        data = json.loads(msg.payload.decode())
        topic = msg.topic
        bank1_changed = False
        bank2_changed = False
        serving_event = None

        # Elevator status updates
        if topic.startswith("elevator/car") and topic.endswith("/status"):
            try:
                car_id = int(topic.split("/")[1].replace("car", ""))
            except (ValueError, IndexError):
                print(f"  [WARN] Malformed MQTT topic: {topic}")
                return
            if car_id in [1, 2, 3]:
                # DEBUG: Capture door state before update
                prev_door = state.elevators[car_id].door if car_id in state.elevators else None

                # update_elevator updates state; outcomes now handled by halls/served from sniffer
                serving_event = state.update_elevator(car_id, data)
                bank1_changed = True

                # DEBUG: Log door state changes
                new_door = state.elevators[car_id].door
                floor = state.elevators[car_id].floor
                if prev_door != new_door:
                    print(f"[MQTT-CAR] {time.time():.3f} Car{car_id} door: {prev_door}→{new_door} F{floor}")

            elif car_id == 4:
                # DEBUG: Capture door state before update
                prev_door = state.elevators[car_id].door if car_id in state.elevators else None

                serving_event = state.update_elevator(car_id, data)
                bank2_changed = True

                # DEBUG: Log door state changes
                new_door = state.elevators[car_id].door
                floor = state.elevators[car_id].floor
                if prev_door != new_door:
                    print(f"[MQTT-CAR] {time.time():.3f} Car{car_id} door: {prev_door}→{new_door} F{floor}")

        # Floor selections updates
        elif topic.startswith("elevator/car") and topic.endswith("/selections"):
            car_id = int(topic.split("/")[1].replace("car", ""))
            if car_id in [1, 2, 3]:
                state.update_selections(car_id, data if isinstance(data, list) else [])
                bank1_changed = True
            elif car_id == 4:
                state.update_selections(car_id, data if isinstance(data, list) else [])
                bank2_changed = True

        # Bank 1 hall call updates (state only - outcomes handled by halls/served topic)
        elif topic == "elevator/bank1/halls/up":
            # Parse new format {"floors": [...], "timestamp": ...} or old format [...]
            if isinstance(data, dict):
                floors = data.get("floors", [])
                msg_timestamp = data.get("timestamp")
            else:
                floors = data if isinstance(data, list) else []
                msg_timestamp = None

            # Check if message is stale (retained from before last disconnect)
            is_stale = False
            if msg_timestamp is not None:
                msg_age = time.time() - msg_timestamp
                if msg_age > HALL_CALL_MAX_AGE:
                    is_stale = True
                    print(f"[MQTT-HC] {time.time():.3f} Bank1 UP: stale message (age={msg_age:.1f}s), syncing state only")

            new_calls = state.update_hall_calls_simple("up", floors)

            # Only trigger tracking for fresh messages
            if new_calls and not is_stale:
                print(f"[MQTT-HC] {time.time():.3f} Bank1 UP: new={[f for f,d in new_calls]}")
                car_states = get_car_states_snapshot(bank=1)
                for floor, direction in new_calls:
                    training_collector.start_tracking(
                        bank=1, floor=floor, direction=direction,
                        car_states=car_states,
                        hall_calls_up=state.hall_calls_up,
                        hall_calls_down=state.hall_calls_down
                    )

            bank1_changed = True

        elif topic == "elevator/bank1/halls/down":
            # Parse new format {"floors": [...], "timestamp": ...} or old format [...]
            if isinstance(data, dict):
                floors = data.get("floors", [])
                msg_timestamp = data.get("timestamp")
            else:
                floors = data if isinstance(data, list) else []
                msg_timestamp = None

            # Check if message is stale (retained from before last disconnect)
            is_stale = False
            if msg_timestamp is not None:
                msg_age = time.time() - msg_timestamp
                if msg_age > HALL_CALL_MAX_AGE:
                    is_stale = True
                    print(f"[MQTT-HC] {time.time():.3f} Bank1 DOWN: stale message (age={msg_age:.1f}s), syncing state only")

            new_calls = state.update_hall_calls_simple("down", floors)

            # Only trigger tracking for fresh messages
            if new_calls and not is_stale:
                print(f"[MQTT-HC] {time.time():.3f} Bank1 DOWN: new={[f for f,d in new_calls]}")
                car_states = get_car_states_snapshot(bank=1)
                for floor, direction in new_calls:
                    training_collector.start_tracking(
                        bank=1, floor=floor, direction=direction,
                        car_states=car_states,
                        hall_calls_up=state.hall_calls_up,
                        hall_calls_down=state.hall_calls_down
                    )

            bank1_changed = True

        # Bank 2 hall call updates (state only - outcomes handled by halls/served topic)
        elif topic == "elevator/bank2/halls/up":
            # Parse new format {"floors": [...], "timestamp": ...} or old format [...]
            if isinstance(data, dict):
                floors = data.get("floors", [])
                msg_timestamp = data.get("timestamp")
            else:
                floors = data if isinstance(data, list) else []
                msg_timestamp = None

            # Check if message is stale (retained from before last disconnect)
            is_stale = False
            if msg_timestamp is not None:
                msg_age = time.time() - msg_timestamp
                if msg_age > HALL_CALL_MAX_AGE:
                    is_stale = True
                    print(f"[MQTT-HC] {time.time():.3f} Bank2 UP: stale message (age={msg_age:.1f}s), syncing state only")

            new_calls = state.update_bank2_hall_calls_simple("up", floors)

            # Only trigger tracking for fresh messages
            if new_calls and not is_stale:
                print(f"[MQTT-HC] {time.time():.3f} Bank2 UP: new={[f for f,d in new_calls]}")
                car_states = get_car_states_snapshot(bank=2)
                for floor, direction in new_calls:
                    training_collector.start_tracking(
                        bank=2, floor=floor, direction=direction,
                        car_states=car_states,
                        hall_calls_up=state.bank2_hall_calls_up,
                        hall_calls_down=state.bank2_hall_calls_down
                    )

            bank2_changed = True

        elif topic == "elevator/bank2/halls/down":
            # Parse new format {"floors": [...], "timestamp": ...} or old format [...]
            if isinstance(data, dict):
                floors = data.get("floors", [])
                msg_timestamp = data.get("timestamp")
            else:
                floors = data if isinstance(data, list) else []
                msg_timestamp = None

            # Check if message is stale (retained from before last disconnect)
            is_stale = False
            if msg_timestamp is not None:
                msg_age = time.time() - msg_timestamp
                if msg_age > HALL_CALL_MAX_AGE:
                    is_stale = True
                    print(f"[MQTT-HC] {time.time():.3f} Bank2 DOWN: stale message (age={msg_age:.1f}s), syncing state only")

            new_calls = state.update_bank2_hall_calls_simple("down", floors)

            # Only trigger tracking for fresh messages
            if new_calls and not is_stale:
                print(f"[MQTT-HC] {time.time():.3f} Bank2 DOWN: new={[f for f,d in new_calls]}")
                car_states = get_car_states_snapshot(bank=2)
                for floor, direction in new_calls:
                    training_collector.start_tracking(
                        bank=2, floor=floor, direction=direction,
                        car_states=car_states,
                        hall_calls_up=state.bank2_hall_calls_up,
                        hall_calls_down=state.bank2_hall_calls_down
                    )

            bank2_changed = True

        # Bank 1 hall call served events (from sniffer)
        elif topic == "elevator/bank1/halls/served":
            floor = data.get("floor")
            direction = data.get("direction")
            serving_car = data.get("car")
            reason = data.get("reason", "unknown")

            if floor and direction and serving_car:
                print(f"[OUTCOME] {time.time():.3f} F{floor} {direction} by Car{serving_car} (sniffer-{reason})")
                car_states = get_car_states_snapshot(bank=1)
                learning.record_outcome(
                    bank=1, floor=floor, direction=direction, actual_car=serving_car,
                    car_states=car_states, hall_calls_up=state.hall_calls_up,
                    hall_calls_down=state.hall_calls_down
                )
                training_collector.record_outcome(
                    bank=1, floor=floor, direction=direction,
                    serving_car=serving_car, car_states=car_states
                )
                # Mark anticipated passenger as boarding
                mark_passenger_boarding(serving_car, floor, direction)
            elif floor and direction:
                # Timeout case - no car identified
                print(f"[OUTCOME] {time.time():.3f} F{floor} {direction} by unknown (sniffer-{reason})")
                training_collector.cancel_tracking(bank=1, floor=floor, direction=direction)

        # Bank 2 hall call served events (from sniffer)
        elif topic == "elevator/bank2/halls/served":
            floor = data.get("floor")
            direction = data.get("direction")
            serving_car = data.get("car")
            reason = data.get("reason", "unknown")

            if floor and direction and serving_car:
                print(f"[OUTCOME] {time.time():.3f} F{floor} {direction} by Car{serving_car} (sniffer-{reason})")
                car_states = get_car_states_snapshot(bank=2)
                learning.record_outcome(
                    bank=2, floor=floor, direction=direction, actual_car=serving_car,
                    car_states=car_states, hall_calls_up=state.bank2_hall_calls_up,
                    hall_calls_down=state.bank2_hall_calls_down
                )
                training_collector.record_outcome(
                    bank=2, floor=floor, direction=direction,
                    serving_car=serving_car, car_states=car_states
                )
                # Mark anticipated passenger as boarding
                mark_passenger_boarding(serving_car, floor, direction)
            elif floor and direction:
                # Timeout case - no car identified
                print(f"[OUTCOME] {time.time():.3f} F{floor} {direction} by unknown (sniffer-{reason})")
                training_collector.cancel_tracking(bank=2, floor=floor, direction=direction)

        # Pending hall calls (cleared by TKE but car still committed; held ~10s by sniffer)
        elif topic in ("elevator/bank1/halls/pending", "elevator/bank2/halls/pending"):
            bank = 1 if "bank1" in topic else 2
            pending = data if isinstance(data, list) else []
            up_floors = sorted({p["floor"] for p in pending if p.get("direction") == "up"})
            down_floors = sorted({p["floor"] for p in pending if p.get("direction") == "down"})
            if bank == 1:
                state.pending_hall_calls_up = up_floors
                state.pending_hall_calls_down = down_floors
            else:
                state.bank2_pending_hall_calls_up = up_floors
                state.bank2_pending_hall_calls_down = down_floors

        # Run predictions for both banks (unified multi-window system).
        # Immediate 0s window runs now; subsequent windows handled in main loop.
        # NOTE: We deliberately do NOT call update_and_publish_virtual_countdowns
        # here. The 1 Hz tick in main() handles the virtual_countdown topic.
        # Triggering here too caused multiple republishes per second during
        # car-motion churn (every car_status change set bank{1,2}_changed).
        # The user-visible countdown only displays whole seconds, so a
        # ~1 s lag on hall-call button press is acceptable.
        if bank1_changed or bank2_changed:
            bank1_preds, bank2_preds = run_predictions()
            publish_predictions(client, bank1_preds, bank=1)
            publish_predictions(client, bank2_preds, bank=2)

        # Handle SERVING refinement if a SERVING event was detected
        if serving_event:
            car_id, serving_dir = serving_event
            refined = handle_serving_refinement(car_id, serving_dir)
            if refined:
                serving_bank = 2 if car_id == 4 else 1
                publish_predictions(client, refined, bank=serving_bank)

    except Exception as e:
        import traceback
        print(f"Error processing message: {e}", file=sys.stderr)
        traceback.print_exc()


def publish_predictions(client, predictions: List[Prediction], bank: int = 1):
    """Publish predictions to MQTT."""
    topic = f"elevator/bank{bank}/predictions"

    if not predictions:
        # Publish empty predictions if no hall calls
        client.publish(topic, json.dumps([]), retain=True)
        return

    # Convert to JSON-serializable format
    payload = []
    for pred in predictions:
        payload.append({
            "floor": pred.floor,
            "direction": pred.direction,
            "predicted_car": pred.predicted_car,
            "eta_seconds": round(pred.eta_seconds, 1),
            "confidence": round(pred.confidence, 2),
            "timestamp": pred.timestamp,
            "reason": pred.reason,
            "window": pred.window
        })

    client.publish(topic, json.dumps(payload), retain=True)

    # Log predictions to console and InfluxDB
    for pred in predictions:
        key = (pred.floor, pred.direction)
        last = state.last_predictions.get(key)

        # Determine if this is new, car changed, or just an ETA update
        is_new = last is None
        car_changed = last is not None and last.predicted_car != pred.predicted_car
        eta_changed = last is not None and abs(last.eta_seconds - pred.eta_seconds) >= 2.0

        if is_new or car_changed:
            # Log new predictions or car changes
            print(f"Bank{bank} Prediction: Floor {pred.floor} {pred.direction.upper()} -> "
                  f"Car {pred.predicted_car} (ETA: {pred.eta_seconds:.0f}s, "
                  f"confidence: {pred.confidence:.0%}) [{pred.reason}]")
            write_prediction_to_influx(pred, bank, reason=pred.reason, is_update=False)
        elif eta_changed:
            # Log significant ETA updates (>= 2 second change)
            write_prediction_to_influx(pred, bank, reason=pred.reason, is_update=True)

        state.last_predictions[key] = pred

    # Clean up stale predictions from tracking
    current_keys = {(p.floor, p.direction) for p in predictions}
    stale = [k for k in state.last_predictions if k not in current_keys]
    for k in stale:
        del state.last_predictions[k]



def generate_virtual_predictions(bank: int = 1) -> List[dict]:
    """
    Generate ambient and hall call predictions for all building floors.

    Returns both:
    - "ambient" predictions: virtual ETAs when no hall call is active
    - "hall_call" predictions: real ETAs from active predictions

    Returns list of {floor, direction, car, eta, confidence, type} dicts.
    """
    # Define which floors/directions to predict
    virtual_calls = [(1, "up")]  # F1: UP only (lobby)
    for floor in BUILDING_FLOORS:
        if floor == 1:
            continue  # already added
        if floor == 42:
            virtual_calls.append((42, "down"))  # F42: DOWN only (top)
        else:
            virtual_calls.append((floor, "up"))
            virtual_calls.append((floor, "down"))

    # Get current real hall calls and active predictions
    if bank == 1:
        active_up = set(state.hall_calls_up or [])
        active_down = set(state.hall_calls_down or [])
        hall_calls_up = state.hall_calls_up or []
        hall_calls_down = state.hall_calls_down or []
        bank_cars = [1, 2, 3]
        active_predictions = state.active_predictions
        ambient_car = state.ambient_car
    else:
        active_up = set(state.bank2_hall_calls_up or [])
        active_down = set(state.bank2_hall_calls_down or [])
        hall_calls_up = state.bank2_hall_calls_up or []
        hall_calls_down = state.bank2_hall_calls_down or []
        bank_cars = [4]
        active_predictions = state.bank2_active_predictions
        ambient_car = state.bank2_ambient_car

    # Build per-car exclude lists from active hall call predictions.
    # Each car's ambient path should exclude hall calls assigned to OTHER cars,
    # so reversal points and intermediate stops reflect only unassigned calls.
    # Without this, a car going UP gets its reversal inflated to the highest
    # DOWN call even when another car is already serving that call.
    per_car_exclude: Dict[int, list] = {car_id: [] for car_id in bank_cars}
    for (pred_floor, pred_dir), pred in active_predictions.items():
        assigned_car = pred.predicted_car
        if assigned_car is not None:
            for car_id in bank_cars:
                if car_id != assigned_car:
                    per_car_exclude[car_id].append((pred_floor, pred_dir))

    results = []

    for floor, direction in virtual_calls:
        # Check if real hall call exists for this floor/direction
        is_real_call = (direction == "up" and floor in active_up) or \
                       (direction == "down" and floor in active_down)

        if is_real_call:
            # Clear ambient car stickiness — real prediction takes over
            ambient_car.pop((floor, direction), None)
            # Use the real prediction ETA
            pred_key = (floor, direction)
            if pred_key in active_predictions:
                pred = active_predictions[pred_key]
                results.append({
                    "floor": floor,
                    "direction": direction,
                    "car": pred.predicted_car,
                    "eta": round(pred.eta_seconds, 1),
                    "confidence": round(pred.confidence, 2),
                    "type": "hall_call"
                })
            continue

        # Generate ambient prediction using the real scoring engine
        # (bypass risk, load penalty, moving bonus, parking queue, etc.)
        candidates = []
        car_states_dict = {}

        for car_id in bank_cars:
            elevator = state.elevators.get(car_id)
            if not elevator or elevator.floor is None:
                continue
            if elevator.motion == "offline" or elevator.independent_service:
                continue

            # Store car state for confidence calculation
            car_states_dict[car_id] = {
                "floor": elevator.floor,
                "motion": elevator.motion,
                "direction": elevator.direction,
                "door": elevator.door,
                "service_direction": elevator.service_direction,
                "selections": elevator.selections or [],
                "is_parking": elevator.is_parking
            }

            # Score using real prediction engine
            # Exclude hall calls assigned to other cars so this car's path
            # doesn't include stops another car will serve
            score, eta, breakdown = score_car_eta(
                elevator, floor, direction, bank,
                exclude_calls=per_car_exclude.get(car_id),
                hall_calls_up=hall_calls_up,
                hall_calls_down=hall_calls_down
            )

            if eta >= 0 and eta < 900:
                candidates.append({
                    "car_id": car_id,
                    "score": score,
                    "eta": eta,
                    "breakdown": breakdown
                })

        if not candidates:
            continue

        # Sort by score (highest first = lowest ETA wins)
        candidates.sort(key=lambda x: x["score"], reverse=True)
        best = candidates[0]

        # Ambient car stickiness: keep previous car unless new one is significantly better
        # Prevents rapid ETA jumps when best-car flips between similar candidates
        key = (floor, direction)
        prev = ambient_car.get(key)
        if prev and len(candidates) > 1:
            prev_car_id, _ = prev
            # Find previous car in current candidates
            prev_candidate = next((c for c in candidates if c["car_id"] == prev_car_id), None)
            if prev_candidate and prev_candidate["car_id"] != best["car_id"]:
                # Same threshold as real predictions: 15% or 3s minimum
                prev_eta = prev_candidate["eta"]
                best_eta = best["eta"]
                threshold = max(3.0, prev_eta * 0.15)
                eta_advantage = prev_eta - best_eta
                if eta_advantage < threshold:
                    # Keep previous car
                    best = prev_candidate

        second_best = next((c for c in candidates if c["car_id"] != best["car_id"]), None)

        # Update ambient car tracking
        ambient_car[key] = (best["car_id"], best["eta"])

        # Calculate confidence
        confidence, conf_reason = calculate_confidence(
            predicted_car=best["car_id"],
            car_state=car_states_dict[best["car_id"]],
            call_floor=floor,
            call_direction=direction,
            bank=bank,
            all_car_states=car_states_dict,
            hall_calls_up=hall_calls_up,
            hall_calls_down=hall_calls_down,
            best_eta=best["eta"],
            second_best_eta=second_best["eta"] if second_best else None
        )

        results.append({
            "floor": floor,
            "direction": direction,
            "car": None,
            "eta": round(best["eta"], 1),
            "confidence": round(confidence, 2),
            "type": "ambient"
        })

    return results


def update_and_publish_virtual_countdowns(client):
    """
    Update countdowns for all building floors and publish to MQTT.

    Includes both:
    - "ambient" predictions: virtual ETAs when no hall call is active
    - "hall_call" predictions: real ETAs from active predictions
    """
    now = time.time()

    for bank in [1, 2]:
        # Generate Quick Access predictions (both ambient and hall_call).
        # No per-key state is kept between ticks — predictions are recomputed
        # from current car positions each call. The 1 Hz tick provides the
        # smooth countdown feel; client-side smoothing for the `predictions`
        # topic lives in web/src/App.js.
        quick_access_preds = generate_virtual_predictions(bank)

        countdown_payload = []

        for pred in quick_access_preds:
            # Apply calibration multiplier to ambient ETAs only — empirical
            # correction for systematic optimism. Real hall_call ETAs are
            # not adjusted; they have their own scoring + outcome tracking.
            raw_eta = pred["eta"]
            if pred.get("type") == "ambient":
                raw_eta = _calibrated_ambient_eta(raw_eta)

            # Compensate for stale car state: if the car is moving but we
            # haven't received a new packet, extrapolate the count-down by
            # the time since the last packet. Cap the offset at 4s — beyond
            # that the car has likely changed state (parked / arrived / lost
            # connectivity) and further extrapolation would just peg at 0.
            car_id = pred.get("car")
            if car_id and raw_eta > 0:
                elevator = state.elevators.get(car_id)
                if elevator and elevator.motion in ("moving", "slowing", "leveling", "brake_release"):
                    staleness = now - elevator.last_update
                    if staleness > 1.5:
                        offset = min(staleness - 1.0, 4.0)
                        raw_eta = max(0, raw_eta - offset)

            # Pull alert for the dispatched car, but don't show a "new stop"
            # alert if the stop is the very floor we're predicting for.
            car_alert = state.car_alerts.get(car_id) if car_id else None
            alert_message = None
            if car_alert and car_alert.get("floor") != pred["floor"]:
                alert_message = car_alert.get("message")

            entry_data = {
                "floor": pred["floor"],
                "direction": pred["direction"],
                "seconds": round(raw_eta),
                "type": pred.get("type", "ambient"),
                "car": car_id if pred.get("type") == "hall_call" else None,
                "alert": alert_message
            }
            if pred.get("type") == "hall_call":
                entry_data["confidence"] = pred.get("confidence", 0.6)
            countdown_payload.append(entry_data)

        # Write debug snapshot for cross-referencing ETA jumps (on change)
        # Get F1 UP ETA for change detection
        f1_up = next((c for c in countdown_payload if c["floor"] == 1 and c["direction"] == "up"), None)
        f1_up_seconds = f1_up["seconds"] if f1_up else None

        if bank == 2:
            last_attr = '_last_f1_up_eta_bank2'
            if not hasattr(state, last_attr) or getattr(state, last_attr) != f1_up_seconds:
                setattr(state, last_attr, f1_up_seconds)
                elev = state.elevators.get(4)
                snapshot = {
                    "timestamp": datetime.now().isoformat(),
                    "bank": 2,
                    "virtual_countdown": [
                        {"floor": c["floor"], "direction": c["direction"], "seconds": c["seconds"]}
                        for c in countdown_payload
                    ],
                    "elevator_states": {
                        "car4": {
                            "floor": elev.floor, "motion": elev.motion, "door": elev.door,
                            "direction": elev.direction, "svc_dir": elev.service_direction,
                            "selections": list(elev.selections) if elev.selections else [],
                            "stop_reason": elev.stop_reason,
                            "current_speed": round(elev.current_speed, 2) if elev.current_speed else None
                        }
                    } if elev else {},
                    "hall_calls": {
                        "up": list(state.bank2_hall_calls_up or []),
                        "down": list(state.bank2_hall_calls_down or [])
                    }
                }
                with open("/data/predictor/virtual_countdown_debug_bank2.jsonl", 'a') as f:
                    f.write(json.dumps(snapshot) + '\n')

        elif bank == 1:
            last_attr = '_last_f1_up_eta_bank1'
            if not hasattr(state, last_attr) or getattr(state, last_attr) != f1_up_seconds:
                setattr(state, last_attr, f1_up_seconds)
                snapshot = {
                    "timestamp": datetime.now().isoformat(),
                    "bank": 1,
                    "virtual_countdown": [
                        {"floor": c["floor"], "direction": c["direction"], "seconds": c["seconds"]}
                        for c in countdown_payload
                    ],
                    "elevator_states": {},
                    "hall_calls": {
                        "up": list(state.hall_calls_up or []),
                        "down": list(state.hall_calls_down or [])
                    }
                }
                for cid in [1, 2, 3]:
                    elev = state.elevators.get(cid)
                    if elev:
                        snapshot["elevator_states"][f"car{cid}"] = {
                            "floor": elev.floor, "motion": elev.motion, "door": elev.door,
                            "direction": elev.direction, "svc_dir": elev.service_direction,
                            "selections": list(elev.selections) if elev.selections else [],
                            "stop_reason": elev.stop_reason,
                            "current_speed": round(elev.current_speed, 2) if elev.current_speed else None
                        }
                with open("/data/predictor/virtual_countdown_debug_bank1.jsonl", 'a') as f:
                    f.write(json.dumps(snapshot) + '\n')

        # Publish virtual countdown
        topic = f"elevator/bank{bank}/virtual_countdown"
        client.publish(topic, json.dumps(countdown_payload), retain=True)


def publish_car_alert(client, car_id: int, alert_type: str, floor: int, message: str):
    """Publish an alert for a specific car."""
    topic = f"elevator/car{car_id}/alert"
    now = time.time()
    payload = {
        "type": alert_type,
        "floor": floor,
        "message": message,
        "timestamp": now,
        "car_id": car_id
    }
    client.publish(topic, json.dumps(payload), retain=True)
    state.car_alerts[car_id] = payload
    print(f"ALERT Car{car_id}: {message}")

    # Add alert to relevant pending predictions in the same bank
    bank = 2 if car_id == 4 else 1
    for key, pred in learning.pending.items():
        if pred.bank == bank:
            pred.alerts.append(payload)


def clear_car_alert(client, car_id: int):
    """Clear alert for a specific car."""
    if car_id in state.car_alerts:
        topic = f"elevator/car{car_id}/alert"
        # Publish empty payload with retain=True to clear retained message
        # Also publish "null" for clients that are currently subscribed
        client.publish(topic, "", retain=True)  # Clear retained message
        alert = state.car_alerts.pop(car_id)
        print(f"CLEAR Car{car_id}: {alert.get('message', 'alert cleared')}")


def detect_eta_jump_reason(car_id: int, elevator: ElevatorState) -> Optional[Tuple[str, int, str]]:
    """
    Detect why ETA jumped significantly.
    Returns (alert_type, floor, message) or None.
    """
    # Check for new selections (new stop)
    prev_sels = state.prev_selections.get(car_id, set())
    curr_sels = set(elevator.selections) if elevator.selections else set()
    new_stops = curr_sels - prev_sels
    if new_stops:
        new_floor = sorted(new_stops)[0]  # Report first new stop
        return ("new_stop", new_floor, f"Delay: New stop on Floor {new_floor}")

    # Check for phantom stop (door opened at unexpected floor - no visible selection or hall call)
    # Show as "new_stop" to user since the effect is the same
    if elevator.door in ("opening", "open") and elevator.door_opened_at:
        elapsed_since_open = time.time() - elevator.door_opened_at
        # Only check within first 2s of door opening (to avoid re-triggering)
        if elapsed_since_open < 2.0:
            floor = elevator.floor
            # Check if this floor was expected (selection or hall call)
            has_selection = floor in curr_sels
            # Check hall calls for this bank
            bank = 2 if car_id == 4 else 1
            if bank == 2:
                has_hall_call = floor in (state.bank2_hall_calls_up or []) or floor in (state.bank2_hall_calls_down or [])
            else:
                has_hall_call = floor in (state.hall_calls_up or []) or floor in (state.hall_calls_down or [])

            if not has_selection and not has_hall_call:
                # Phantom stop - door opened with no visible reason
                return ("new_stop", floor, f"Delay: New stop on Floor {floor}")

    # Check for door held open (dwell exceeding average)
    if elevator.door == "open" and elevator.door_opened_at:
        avg_dwell = _timing.get("avg_dwell_time", 12.0)
        elapsed = time.time() - elevator.door_opened_at
        threshold = max(avg_dwell * 2.5, avg_dwell + 15.0)  # Conservative - only truly unusual stops
        if elapsed > threshold:
            return ("door_held", elevator.floor, f"Delay: Door held on Floor {elevator.floor}")

    return None


def should_clear_alert(alert: dict, elevator: ElevatorState) -> bool:
    """Check if alert condition has resolved."""
    alert_type = alert.get("type")
    alert_floor = alert.get("floor")

    if alert_type == "door_held":
        # Clear when door closes or car moves away
        if elevator.door != "open" or elevator.floor != alert_floor:
            return True

    elif alert_type == "new_stop":
        # Clear when car has passed the floor or floor is no longer in selections
        curr_sels = set(elevator.selections) if elevator.selections else set()
        if alert_floor not in curr_sels:
            return True
        if elevator.floor == alert_floor and elevator.motion == "stopped":
            return True

    elif alert_type == "phantom_stop":
        # Clear when door closes or car moves away (same as door_held)
        if elevator.door != "open" or elevator.floor != alert_floor:
            return True

    elif alert_type == "delay_stop":
        # Clear when door closes or car moves away
        if elevator.door != "open" or elevator.floor != alert_floor:
            return True

    elif alert_type == "waiting":
        # Clear when car gets a selection, starts moving, or leaves the floor
        if elevator.selections:
            return True
        if elevator.motion in ("moving", "slowing"):
            return True
        if elevator.floor != alert_floor:
            return True

    return False


# ═══════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════

def main():
    """Main entry point."""
    print("Starting Elevator Dispatch Predictor...")
    print("Monitoring Bank 1 (Cars 1, 2, 3) and Bank 2 (Car 4)")
    print(f"Multi-window prediction tracking: {PREDICTION_WINDOWS}s intervals")
    print(f"Published method: eta_first (lowest ETA wins)")

    # Initial load of per-car timing from InfluxDB
    timing_loader.refresh()
    if timing_loader.per_car:
        print(f"Per-car timing loaded for {len(timing_loader.per_car)} cars")
    else:
        print("Per-car timing: using static defaults (InfluxDB data not yet available)")

    # Initialize MQTT client
    client = mqtt.Client()
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = lambda c, u, m: on_message(c, u, m)

    if MQTT_USERNAME and MQTT_PASSWORD:
        client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
        print(f"Using MQTT authentication for user: {MQTT_USERNAME}")

    try:
        client.connect(MQTT_BROKER, MQTT_PORT, 60)
    except Exception as e:
        print(f"Failed to connect to MQTT broker: {e}", file=sys.stderr)
        sys.exit(1)

    # Use loop_start() so we can also process scheduled predictions
    client.loop_start()

    # Track last snapshot time for training data (1-second intervals)
    last_snapshot_time = time.time()
    # Track last ETA refresh time (2-second intervals)
    last_eta_refresh_time = time.time()
    # Track last countdown publish time (1-second intervals)
    last_countdown_time = time.time()
    # Track last stale prediction cleanup time (60-second intervals)
    last_cleanup_time = time.time()

    # Run forever with periodic check for scheduled predictions
    try:
        while True:
            # Check for scheduled window predictions every 0.5 seconds
            time.sleep(0.5)

            # Process any due scheduled predictions (both banks)
            bank1_preds, bank2_preds = run_predictions()
            publish_predictions(client, bank1_preds, bank=1)
            publish_predictions(client, bank2_preds, bank=2)

            now = time.time()

            # Refresh ETAs every 2 seconds and publish if changed significantly
            if now - last_eta_refresh_time >= 2.0:
                bank1_updates, bank2_updates = refresh_etas(client)
                if bank1_updates:
                    # Publish ALL active bank1 predictions (with updated ETAs)
                    publish_predictions(client, list(state.active_predictions.values()), bank=1)
                if bank2_updates:
                    # Publish ALL active bank2 predictions (with updated ETAs)
                    publish_predictions(client, list(state.bank2_active_predictions.values()), bank=2)
                last_eta_refresh_time = now

            # Periodic refresh of per-car timing from InfluxDB (every 5 min)
            if timing_loader.needs_refresh():
                timing_loader.refresh()

            # Periodic cleanup of stale pending predictions (every 60 seconds)
            if now - last_cleanup_time >= 60.0:
                removed_preds = learning.cleanup_stale_predictions(max_age_seconds=600)  # 10 min timeout
                removed_tracking = training_collector.cleanup_stale_tracking(max_age_seconds=600)
                if removed_preds > 0 or removed_tracking > 0:
                    print(f"[CLEANUP] Removed {removed_preds} stale prediction(s), {removed_tracking} stale tracking(s)")
                last_cleanup_time = now

            # Capture training data snapshots every 1 second (both banks)
            if now - last_snapshot_time >= 1.0:
                # Bank 1 snapshots
                car_states_bank1 = get_car_states_snapshot(bank=1)
                training_collector.capture_snapshot(car_states_bank1)
                # Bank 2 snapshots
                car_states_bank2 = get_car_states_snapshot(bank=2)
                training_collector.capture_snapshot(car_states_bank2)
                last_snapshot_time = now

            # Publish virtual countdown updates every 1 second (ETAs for all floors)
            if now - last_countdown_time >= 1.0:
                update_and_publish_virtual_countdowns(client)
                last_countdown_time = now

    except KeyboardInterrupt:
        print("\nShutting down predictor...")
        stats = training_collector.get_stats()
        print(f"Training data: {stats['records_written']} records written")
    finally:
        client.loop_stop()
        client.disconnect()
        print("Disconnected from MQTT broker")


if __name__ == "__main__":
    main()
