#!/usr/bin/env python3
"""
Elevator Analytics API
======================
REST API providing analytics and insights on elevator usage patterns.

Version: 1.1 - Fixed query issues with trip counting

Endpoints:
- GET /api/stats - Overall statistics for all elevators
- GET /api/stats/<car_id> - Statistics for specific elevator
- GET /api/trips - Recent trips with metrics
- GET /api/usage - Usage patterns and trends
"""

import os
import json
from datetime import datetime, timedelta
from flask import Flask, jsonify, request
from flask_cors import CORS
from influxdb_client import InfluxDBClient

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

# InfluxDB Settings (from config file)
INFLUXDB_URL = normalize_url(config.get("influxdb", {}).get("url", "http://influxdb:8086"))
INFLUXDB_TOKEN = config.get("influxdb", {}).get("token", "my-super-secret-auth-token")

# Hour-of-day charts: LOCAL_TIMEZONE (IANA name) for Python-side bucketing,
# LOCAL_UTC_OFFSET_HOURS for the Flux-side query. Both default to UTC.
LOCAL_UTC_OFFSET_HOURS = int(os.environ.get('LOCAL_UTC_OFFSET_HOURS', '0'))
INFLUXDB_ORG = config.get("influxdb", {}).get("org", "elevator")
INFLUXDB_BUCKET = config.get("influxdb", {}).get("bucket", "elevator_data")

# Known parking floors (used to filter out parking events from analytics)
PARKING_FLOORS = {1, 10, 31}

# =============================================================================
# Flask App
# =============================================================================

app = Flask(__name__)
CORS(app)  # Enable CORS for web dashboard

# InfluxDB client
influx_client = InfluxDBClient(
    url=INFLUXDB_URL,
    token=INFLUXDB_TOKEN,
    org=INFLUXDB_ORG
)
query_api = influx_client.query_api()


# =============================================================================
# Helper Functions
# =============================================================================

def execute_query(query: str):
    """Execute InfluxDB query and return results as list of dicts."""
    try:
        print(f"Executing query: {query[:100]}...")  # Debug
        tables = query_api.query(query)
        results = []

        print(f"Got {len(tables)} tables from InfluxDB")  # Debug

        for table in tables:
            for record in table.records:
                # Build result dict from record values
                result = {**record.values}

                # Only add value if it exists (may not exist if we renamed _value)
                try:
                    result['value'] = record.get_value()
                except (KeyError, AttributeError):
                    pass

                # Only add time if it exists (not present in aggregated queries)
                try:
                    result['time'] = record.get_time()
                except (KeyError, AttributeError):
                    pass

                # Only add field if it exists
                try:
                    result['field'] = record.get_field()
                except (KeyError, AttributeError):
                    pass

                results.append(result)

        print(f"Processed {len(results)} records")  # Debug
        return results
    except Exception as e:
        print(f"Query error: {e}")
        import traceback
        traceback.print_exc()
        return []


# =============================================================================
# API Endpoints
# =============================================================================

@app.route('/api/health', methods=['GET'])
def health_check():
    """Health check endpoint."""
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.utcnow().isoformat(),
        'influxdb': INFLUXDB_URL
    })


@app.route('/api/stats', methods=['GET'])
def get_overall_stats():
    """
    Get overall statistics for all elevators.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    """
    period = request.args.get('period', '24h')

    # Query total trips (count trip_duration records as proxy for number of trips)
    trips_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["_field"] == "trip_duration")
      |> group(columns: ["car_id"])
      |> count()
    '''

    # Query total floors traveled
    floors_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["_field"] == "floors_traveled")
      |> group(columns: ["car_id"])
      |> sum()
    '''

    # Query average trip duration
    duration_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["_field"] == "trip_duration")
      |> mean()
    '''

    # Query average speed
    speed_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["_field"] == "avg_speed")
      |> mean()
    '''

    trips_data = execute_query(trips_query)
    floors_data = execute_query(floors_query)
    duration_data = execute_query(duration_query)
    speed_data = execute_query(speed_query)

    # Process results per car
    stats_by_car = {}
    for item in trips_data:
        car_id = item.get('car_id', 'unknown')
        stats_by_car[car_id] = {'total_trips': item.get('value', 0)}

    for item in floors_data:
        car_id = item.get('car_id', 'unknown')
        if car_id in stats_by_car:
            stats_by_car[car_id]['total_floors'] = item.get('value', 0)

    # Overall averages
    avg_duration = duration_data[0].get('value', 0) if duration_data else 0
    avg_speed = speed_data[0].get('value', 0) if speed_data else 0

    # Calculate totals
    total_trips = sum(stats.get('total_trips', 0) for stats in stats_by_car.values())
    total_floors = sum(stats.get('total_floors', 0) for stats in stats_by_car.values())

    return jsonify({
        'period': period,
        'summary': {
            'total_trips': int(total_trips),
            'total_floors_traveled': int(total_floors),
            'avg_trip_duration': round(avg_duration, 2),
            'avg_speed_floors_per_min': round(avg_speed, 2)
        },
        'by_car': stats_by_car
    })


@app.route('/api/stats/<int:car_id>', methods=['GET'])
def get_car_stats(car_id):
    """
    Get statistics for specific elevator car.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    """
    period = request.args.get('period', '24h')

    # Query trips for specific car
    trips_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["car_id"] == "{car_id}")
      |> filter(fn: (r) => r["_field"] == "trip_duration")
      |> count()
    '''

    # Query floors traveled
    floors_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["car_id"] == "{car_id}")
      |> filter(fn: (r) => r["_field"] == "floors_traveled")
      |> sum()
    '''

    # Query average metrics
    avg_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["car_id"] == "{car_id}")
      |> mean()
    '''

    trips_data = execute_query(trips_query)
    floors_data = execute_query(floors_query)
    avg_data = execute_query(avg_query)

    total_trips = trips_data[0].get('value', 0) if trips_data else 0
    total_floors = floors_data[0].get('value', 0) if floors_data else 0

    # Extract averages
    averages = {}
    for item in avg_data:
        field = item.get('field', '')
        averages[field] = item.get('value', 0)

    return jsonify({
        'car_id': car_id,
        'period': period,
        'total_trips': int(total_trips),
        'total_floors_traveled': int(total_floors),
        'avg_trip_duration': round(averages.get('trip_duration', 0), 2),
        'avg_floors_per_trip': round(averages.get('floors_traveled', 0), 2),
        'avg_speed_floors_per_min': round(averages.get('avg_speed', 0), 2)
    })


@app.route('/api/trips', methods=['GET'])
def get_recent_trips():
    """
    Get recent trips with metrics.

    Query params:
    - limit: Number of trips to return (default 100)
    - car_id: Filter by specific car (optional)
    """
    limit = request.args.get('limit', '100')
    car_id = request.args.get('car_id')

    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -7d)
      |> filter(fn: (r) => r["_measurement"] == "trip")
    '''

    if car_id:
        query += f'''
      |> filter(fn: (r) => r["car_id"] == "{car_id}")
    '''

    query += f'''
      |> sort(columns: ["_time"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    # Group by time to combine fields
    trips_by_time = {}
    for item in results:
        time_key = item.get('time').isoformat() if item.get('time') else 'unknown'
        car = item.get('car_id', 'unknown')
        key = f"{time_key}_{car}"

        if key not in trips_by_time:
            trips_by_time[key] = {
                'time': item.get('time').isoformat() if item.get('time') else None,
                'car_id': car
            }

        field = item.get('field', '')
        trips_by_time[key][field] = item.get('value', 0)

    trips = list(trips_by_time.values())

    return jsonify({
        'trips': trips,
        'count': len(trips)
    })


@app.route('/api/usage', methods=['GET'])
def get_usage_patterns():
    """
    Get usage patterns and trends.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 7d
    - interval: Aggregation interval (1h, 6h, 1d) - default 1h
    """
    period = request.args.get('period', '7d')
    interval = request.args.get('interval', '1h')

    # Query trips over time
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip")
      |> filter(fn: (r) => r["_field"] == "floors_traveled")
      |> aggregateWindow(every: {interval}, fn: count, createEmpty: false)
      |> yield(name: "trips_per_interval")
    '''

    results = execute_query(query)

    # Format for charting
    usage_data = []
    for item in results:
        usage_data.append({
            'time': item.get('time').isoformat() if item.get('time') else None,
            'car_id': item.get('car_id', 'unknown'),
            'trip_count': int(item.get('value', 0))
        })

    return jsonify({
        'period': period,
        'interval': interval,
        'data': usage_data
    })


@app.route('/api/floor-popularity', methods=['GET'])
def get_floor_popularity():
    """
    Get most visited floors, separating regular stops from parking stops.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 7d
    - limit: Number of floors to return (default 20)
    """
    period = request.args.get('period', '7d')
    limit = int(request.args.get('limit', '20'))

    # Query floor stops - count actual stops at each floor, excluding parking stops
    # Filter out both is_parked=True AND known parking floors (for old data before fix)
    parking_floors_condition = " and ".join([f"r._value != {f}" for f in PARKING_FLOORS])
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "floor_stop")
      |> filter(fn: (r) => r["_field"] == "floor")
      |> filter(fn: (r) => r["is_parked"] != "True" and {parking_floors_condition})
      |> map(fn: (r) => ({{r with floor: r._value}}))
      |> group(columns: ["floor"])
      |> count(column: "_value")
      |> rename(columns: {{_value: "visit_count"}})
      |> group()
      |> sort(columns: ["visit_count"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    floor_counts = []
    for item in results:
        floor_num = int(item.get('floor', 0))
        floor_counts.append({
            'floor': floor_num,
            'floor_label': f"Floor {floor_num}",
            'visits': int(item.get('visit_count', 0))
        })

    return jsonify({
        'period': period,
        'floors': floor_counts
    })


@app.route('/api/floor-pairs', methods=['GET'])
def get_floor_pairs():
    """
    Get most common floor pairs (origin → destination), with parking indicator.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 7d
    - limit: Number of pairs to return (default 20)
    """
    period = request.args.get('period', '7d')
    limit = int(request.args.get('limit', '20'))

    # Query stop-to-stop trip pairs (actual consecutive stops), excluding parking stops
    # Filter out both is_parked=True AND trips to/from known parking floors (for old data)
    from_parking_condition = " and ".join([f"r.from_floor != {f}.0" for f in PARKING_FLOORS])
    to_parking_condition = " and ".join([f"r.to_floor != {f}.0" for f in PARKING_FLOORS])
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "trip_pair")
      |> filter(fn: (r) => r["_field"] == "from_floor" or r["_field"] == "to_floor")
      |> filter(fn: (r) => r["is_parked"] != "True")
      |> pivot(rowKey:["_time", "car_id"], columnKey: ["_field"], valueColumn: "_value")
      |> filter(fn: (r) => {from_parking_condition} and {to_parking_condition})
      |> group(columns: ["from_floor", "to_floor"])
      |> count(column: "car_id")
      |> rename(columns: {{car_id: "pair_count"}})
      |> group()
      |> sort(columns: ["pair_count"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    print(f"Floor pairs query returned {len(results)} results")
    if results:
        print(f"First result: {results[0]}")

    floor_pairs = []
    for item in results:
        from_floor = item.get('from_floor')
        to_floor = item.get('to_floor')
        count = item.get('pair_count', 0)

        if from_floor is not None and to_floor is not None:
            floor_pairs.append({
                'from_floor': int(from_floor),
                'to_floor': int(to_floor),
                'count': int(count)
            })

    return jsonify({
        'period': period,
        'pairs': floor_pairs
    })


@app.route('/api/stops-by-hour', methods=['GET'])
def get_stops_by_hour():
    """
    Get number of elevator stops per hour of day (local time).

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 7d
    """
    period = request.args.get('period', '7d')

    # Query motion changes where elevator stops, aggregated by hour (local time)
    query = f'''
    import "date"
    import "experimental"

    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "motion_change")
      |> filter(fn: (r) => r["_field"] == "to_state")
      |> filter(fn: (r) => r["_value"] == "stopped" or r["_value"] == "leveling")
      |> map(fn: (r) => ({{r with
          et_time: experimental.addDuration(d: {LOCAL_UTC_OFFSET_HOURS}h, to: r._time),
      }}))
      |> map(fn: (r) => ({{r with hour: uint(v: date.hour(t: r.et_time))}}))
      |> group(columns: ["hour"])
      |> count(column: "_value")
      |> rename(columns: {{_value: "stop_count"}})
      |> group()
      |> sort(columns: ["hour"])
    '''

    results = execute_query(query)

    hourly_stops = []
    for item in results:
        hour = item.get('hour')
        count = item.get('stop_count', 0)

        if hour is not None:
            # Format hour as 12-hour time
            hour_int = int(hour)
            am_pm = "AM" if hour_int < 12 else "PM"
            display_hour = hour_int if hour_int <= 12 else hour_int - 12
            if display_hour == 0:
                display_hour = 12

            hourly_stops.append({
                'hour': hour_int,
                'hour_label': f"{display_hour} {am_pm}",
                'stops': int(count)
            })

    return jsonify({
        'period': period,
        'hourly_stops': hourly_stops
    })


@app.route('/api/behavior-anomalies', methods=['GET'])
def get_behavior_anomalies():
    """
    Detect behavioral anomalies in elevator performance.

    Analyzes state durations (leveling, door operations, etc.) to identify:
    - Cars with slower/faster than average behavior
    - Floors with unusual transition times
    - Specific state anomalies requiring maintenance

    Query parameters:
    - period: Time period (1h, 6h, 24h, 7d, 30d) - default: 24h
    - threshold: Anomaly threshold multiplier - default: 1.5 (50% deviation)
    """
    period = request.args.get('period', '24h')
    threshold = float(request.args.get('threshold', '1.5'))

    # Query to get average duration by state, car, and floor
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "state_duration")
      |> filter(fn: (r) => r["_field"] == "duration")
      |> group(columns: ["state", "car_id", "floor"])
      |> mean(column: "_value")
      |> rename(columns: {{_value: "avg_duration"}})
      |> yield(name: "by_car_floor")
    '''

    car_floor_data = execute_query(query)

    # Query to get overall average by state (baseline)
    baseline_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "state_duration")
      |> filter(fn: (r) => r["_field"] == "duration")
      |> group(columns: ["state"])
      |> mean(column: "_value")
      |> rename(columns: {{_value: "baseline_avg"}})
      |> yield(name: "baseline")
    '''

    baseline_data = execute_query(baseline_query)

    # Build baseline lookup
    baseline = {}
    for record in baseline_data:
        state = record.get('state', 'unknown')
        baseline[state] = record.get('baseline_avg', 0)

    # Find anomalies
    anomalies = []
    for record in car_floor_data:
        state = record.get('state', 'unknown')
        car_id = record.get('car_id', 'unknown')
        floor = record.get('floor', 'unknown')
        avg_duration = record.get('avg_duration', 0)

        if state in baseline and baseline[state] > 0:
            baseline_avg = baseline[state]
            deviation = avg_duration / baseline_avg

            # Check if deviation exceeds threshold
            if deviation >= threshold or deviation <= (1.0 / threshold):
                anomaly_type = 'slower' if deviation >= threshold else 'faster'
                anomalies.append({
                    'car_id': car_id,
                    'floor': floor,
                    'state': state,
                    'avg_duration': round(avg_duration, 2),
                    'baseline_avg': round(baseline_avg, 2),
                    'deviation_ratio': round(deviation, 2),
                    'anomaly_type': anomaly_type,
                    'severity': 'high' if abs(deviation - 1.0) > 1.0 else 'medium'
                })

    # Sort by deviation ratio (most anomalous first)
    anomalies.sort(key=lambda x: abs(x['deviation_ratio'] - 1.0), reverse=True)

    # Group anomalies by type for summary
    by_car = {}
    by_floor = {}
    by_state = {}

    for anomaly in anomalies:
        car_id = anomaly['car_id']
        floor = anomaly['floor']
        state = anomaly['state']

        if car_id not in by_car:
            by_car[car_id] = []
        by_car[car_id].append(anomaly)

        if floor not in by_floor:
            by_floor[floor] = []
        by_floor[floor].append(anomaly)

        if state not in by_state:
            by_state[state] = []
        by_state[state].append(anomaly)

    # Create summary
    summary = {
        'total_anomalies': len(anomalies),
        'affected_cars': len(by_car),
        'affected_floors': len(by_floor),
        'affected_states': len(by_state),
        'high_severity': len([a for a in anomalies if a['severity'] == 'high']),
        'medium_severity': len([a for a in anomalies if a['severity'] == 'medium'])
    }

    return jsonify({
        'period': period,
        'threshold': threshold,
        'summary': summary,
        'anomalies': anomalies[:50],  # Limit to top 50
        'by_car': {car: len(items) for car, items in by_car.items()},
        'by_floor': {floor: len(items) for floor, items in by_floor.items()},
        'by_state': {state: len(items) for state, items in by_state.items()}
    })


@app.route('/api/door-retry-sequences', methods=['GET'])
def get_door_retry_sequences():
    """
    Get door retry sequence events - when doors try to open multiple times.

    Query parameters:
    - period: Time period (1h, 6h, 24h, 7d, 30d) - default: 24h
    """
    period = request.args.get('period', '24h')

    # Query door retry sequences
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "door_retry_sequence")
      |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
      |> sort(columns: ["_time"], desc: true)
      |> limit(n: 100)
    '''

    events = execute_query(query)

    # Also get summary by car/floor
    summary_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "door_retry_sequence")
      |> filter(fn: (r) => r["_field"] == "retry_count")
      |> group(columns: ["car_id", "floor", "outcome"])
      |> count()
      |> group()
    '''

    summary_data = execute_query(summary_query)

    # Build summary
    by_car = {}
    by_floor = {}
    by_outcome = {'completed': 0, 'abandoned': 0}
    total_events = 0

    for record in summary_data:
        car_id = record.get('car_id', 'unknown')
        floor = record.get('floor', 'unknown')
        outcome = record.get('outcome', 'unknown')
        count = int(record.get('_value', 0))

        total_events += count

        if car_id not in by_car:
            by_car[car_id] = 0
        by_car[car_id] += count

        if floor not in by_floor:
            by_floor[floor] = 0
        by_floor[floor] += count

        if outcome in by_outcome:
            by_outcome[outcome] += count

    # Format events for response
    formatted_events = []
    for event in events:
        formatted_events.append({
            'timestamp': event.get('_time', ''),
            'car_id': event.get('car_id', 'unknown'),
            'floor': event.get('floor', 'unknown'),
            'outcome': event.get('outcome', 'unknown'),
            'retry_count': int(event.get('retry_count', 0)),
            'total_duration': round(float(event.get('total_duration', 0)), 2)
        })

    # Sort floors by count for "problematic floors" list
    problematic_floors = sorted(
        [(floor, count) for floor, count in by_floor.items()],
        key=lambda x: x[1],
        reverse=True
    )[:10]

    return jsonify({
        'period': period,
        'summary': {
            'total_events': total_events,
            'completed': by_outcome['completed'],
            'abandoned': by_outcome['abandoned'],
            'affected_cars': len(by_car),
            'affected_floors': len(by_floor)
        },
        'events': formatted_events,
        'by_car': by_car,
        'by_floor': by_floor,
        'problematic_floors': problematic_floors
    })


@app.route('/api/hall-calls', methods=['GET'])
def get_hall_calls():
    """
    Get hall call history showing when floors were called and assigned to cars.

    Query params:
    - period: Time period (1h, 6h, 12h, 24h) - default 6h
    - car: Filter by car ID (optional)
    - bank: Filter by bank number (optional)
    - limit: Max number of results (default 100)
    """
    period = request.args.get('period', '6h')
    car_filter = request.args.get('car')
    bank_filter = request.args.get('bank')
    limit = int(request.args.get('limit', '100'))

    # Build query filters
    filters = [
        f'r["_measurement"] == "hall_call"',
        f'r["_field"] == "floor"'
    ]

    if car_filter:
        filters.append(f'r["car_id"] == "{car_filter}"')

    if bank_filter:
        filters.append(f'r["bank"] == "{bank_filter}"')

    filter_str = ' and '.join(filters)

    # Query hall calls
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => {filter_str})
      |> sort(columns: ["_time"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    # Format results
    hall_calls = []
    for item in results:
        hall_calls.append({
            'timestamp': item.get('_time'),
            'car': int(item.get('car_id', 0)),
            'bank': int(item.get('bank', 0)),
            'floor': int(item.get('_value', 0)),
            'source': item.get('source', 'unknown')
        })

    # Calculate summary stats
    floor_stats = {}
    car_stats = {}

    for call in hall_calls:
        floor = call['floor']
        car = call['car']

        # Count by floor
        if floor not in floor_stats:
            floor_stats[floor] = 0
        floor_stats[floor] += 1

        # Count by car
        if car not in car_stats:
            car_stats[car] = 0
        car_stats[car] += 1

    # Sort floor stats
    top_floors = sorted(
        [{'floor': f, 'calls': c} for f, c in floor_stats.items()],
        key=lambda x: x['calls'],
        reverse=True
    )[:10]

    return jsonify({
        'period': period,
        'total_calls': len(hall_calls),
        'calls': hall_calls,
        'top_floors': top_floors,
        'calls_by_car': car_stats
    })


@app.route('/api/hall-call-popularity', methods=['GET'])
def get_hall_call_popularity():
    """
    Get most popular hall call floors by direction (up/down).

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 7d
    - limit: Number of floors to return per direction (default 15)
    """
    period = request.args.get('period', '7d')
    limit_param = request.args.get('limit')
    limit = int(limit_param) if limit_param else 100  # Default to 100 (all floors)

    # Query hall calls grouped by floor and direction
    # Duplicate _value to preserve floor number, then group and count
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "hall_call")
      |> filter(fn: (r) => r["_field"] == "floor")
      |> duplicate(column: "_value", as: "floor")
      |> group(columns: ["direction", "floor"])
      |> count()
      |> group(columns: ["direction"])
      |> sort(columns: ["_value"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    # Organize by direction
    up_calls = []
    down_calls = []

    for item in results:
        direction = item.get('direction', 'unknown')
        floor = item.get('floor', 0)  # The duplicated floor number
        count = int(item.get('_value', 0))  # The count result

        if not floor:
            continue
        entry = {'floor': int(floor), 'count': count}

        if direction == 'up':
            up_calls.append(entry)
        elif direction == 'down':
            down_calls.append(entry)

    # Sort by count descending
    up_calls.sort(key=lambda x: x['count'], reverse=True)
    down_calls.sort(key=lambda x: x['count'], reverse=True)

    return jsonify({
        'period': period,
        'up': up_calls[:limit],
        'down': down_calls[:limit],
        'total_up': sum(c['count'] for c in up_calls),
        'total_down': sum(c['count'] for c in down_calls)
    })


@app.route('/api/floor-selection-popularity', methods=['GET'])
def get_floor_selection_popularity():
    """
    Get most popular in-cabin floor selections.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 7d
    - limit: Number of floors to return (default 15)
    - car: Filter by car ID (optional)
    """
    period = request.args.get('period', '7d')
    limit = int(request.args.get('limit', '15'))
    car_filter = request.args.get('car')

    # Build filter
    car_condition = f' and r["car_id"] == "{car_filter}"' if car_filter else ''

    # Query floor selections grouped by floor
    # Duplicate _value to preserve floor number, then group and count
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "floor_selection"{car_condition})
      |> filter(fn: (r) => r["_field"] == "floor")
      |> duplicate(column: "_value", as: "floor")
      |> group(columns: ["floor"])
      |> count()
      |> group()
      |> sort(columns: ["_value"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    # Format results
    selections = []
    for item in results:
        floor = item.get('floor', 0)  # The duplicated floor number
        count = int(item.get('_value', 0))  # The count result
        if floor:
            selections.append({'floor': int(floor), 'count': count})

    # Sort by count descending
    selections.sort(key=lambda x: x['count'], reverse=True)

    # Also get per-car breakdown
    car_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "floor_selection")
      |> filter(fn: (r) => r["_field"] == "floor")
      |> group(columns: ["car_id"])
      |> count()
      |> rename(columns: {{_value: "count"}})
    '''

    car_results = execute_query(car_query)
    by_car = {}
    for item in car_results:
        car_id = item.get('car_id', '0')
        count = int(item.get('count', 0))
        by_car[f'car{car_id}'] = count

    return jsonify({
        'period': period,
        'floors': selections[:limit],
        'total': sum(s['count'] for s in selections),
        'by_car': by_car
    })


@app.route('/api/hall-call-wait-time', methods=['GET'])
def get_hall_call_wait_time():
    """
    Get average hall call wait time statistics by bank.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    """
    period = request.args.get('period', '24h')

    # Query average wait time by bank
    by_bank_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "hall_call_served")
      |> filter(fn: (r) => r["_field"] == "wait_time")
      |> group(columns: ["bank"])
      |> mean()
    '''

    # Query average wait time by bank and direction
    by_bank_direction_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "hall_call_served")
      |> filter(fn: (r) => r["_field"] == "wait_time")
      |> group(columns: ["bank", "direction"])
      |> mean()
    '''

    # Query count of served calls by bank
    count_by_bank_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "hall_call_served")
      |> filter(fn: (r) => r["_field"] == "wait_time")
      |> group(columns: ["bank"])
      |> count()
    '''

    bank_results = execute_query(by_bank_query)
    bank_direction_results = execute_query(by_bank_direction_query)
    count_results = execute_query(count_by_bank_query)

    # Process results by bank
    by_bank = {}
    for item in bank_results:
        bank = item.get('bank', '0')
        wait_time = item.get('_value', 0)
        by_bank[bank] = {
            'avg_wait_time': round(wait_time, 1) if wait_time else 0,
            'by_direction': {}
        }

    # Add direction breakdown per bank
    for item in bank_direction_results:
        bank = item.get('bank', '0')
        direction = item.get('direction', 'unknown')
        wait_time = item.get('_value', 0)
        if bank in by_bank:
            by_bank[bank]['by_direction'][direction] = round(wait_time, 1) if wait_time else 0

    # Add count per bank
    for item in count_results:
        bank = item.get('bank', '0')
        count = item.get('_value', 0)
        if bank in by_bank:
            by_bank[bank]['total_served'] = int(count)

    # Calculate overall stats
    total_served = sum(b.get('total_served', 0) for b in by_bank.values())
    if total_served > 0:
        weighted_avg = sum(
            b.get('avg_wait_time', 0) * b.get('total_served', 0)
            for b in by_bank.values()
        ) / total_served
    else:
        weighted_avg = 0

    return jsonify({
        'period': period,
        'avg_wait_time': round(weighted_avg, 1),
        'total_served': total_served,
        'by_bank': by_bank
    })


@app.route('/api/prediction-accuracy', methods=['GET'])
def get_prediction_accuracy():
    """
    Get dispatch prediction accuracy statistics.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    """
    period = request.args.get('period', '24h')

    # Get latest accuracy by bank
    accuracy_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "prediction_accuracy")
      |> filter(fn: (r) => r["_field"] == "accuracy_pct" or r["_field"] == "total_predictions" or r["_field"] == "correct_predictions")
      |> last()
      |> pivot(rowKey:["_time", "bank"], columnKey: ["_field"], valueColumn: "_value")
    '''

    # Get outcomes breakdown
    outcomes_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "dispatch_outcomes")
      |> filter(fn: (r) => r["_field"] == "correct_int")
      |> group(columns: ["bank", "correct"])
      |> count()
    '''

    # Get accuracy over time (hourly)
    accuracy_over_time_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "prediction_accuracy")
      |> filter(fn: (r) => r["_field"] == "accuracy_pct")
      |> aggregateWindow(every: 1h, fn: last, createEmpty: false)
    '''

    accuracy_results = execute_query(accuracy_query)
    outcomes_results = execute_query(outcomes_query)
    over_time_results = execute_query(accuracy_over_time_query)

    # Process by bank
    by_bank = {}
    for item in accuracy_results:
        bank = item.get('bank', '0')
        by_bank[bank] = {
            'accuracy_pct': round(item.get('accuracy_pct', 0), 1),
            'total_predictions': int(item.get('total_predictions', 0)),
            'correct_predictions': int(item.get('correct_predictions', 0))
        }

    # Process outcomes
    for item in outcomes_results:
        bank = item.get('bank', '0')
        correct = item.get('correct', 'false')
        count = int(item.get('_value', 0))

        if bank not in by_bank:
            by_bank[bank] = {'accuracy_pct': 0, 'total_predictions': 0, 'correct_predictions': 0}

        if correct == 'true':
            by_bank[bank]['correct_count'] = count
        else:
            by_bank[bank]['incorrect_count'] = count

    # Process over time
    accuracy_timeline = []
    for item in over_time_results:
        timestamp = item.get('_time')
        accuracy = item.get('_value', 0)
        bank = item.get('bank', '0')
        if timestamp:
            accuracy_timeline.append({
                'time': timestamp.isoformat() if hasattr(timestamp, 'isoformat') else str(timestamp),
                'bank': bank,
                'accuracy_pct': round(accuracy, 1)
            })

    # Calculate overall stats
    total_predictions = sum(b.get('total_predictions', 0) for b in by_bank.values())
    correct_predictions = sum(b.get('correct_predictions', 0) for b in by_bank.values())
    overall_accuracy = (correct_predictions / total_predictions * 100) if total_predictions > 0 else 0

    return jsonify({
        'period': period,
        'overall': {
            'accuracy_pct': round(overall_accuracy, 1),
            'total_predictions': total_predictions,
            'correct_predictions': correct_predictions
        },
        'by_bank': by_bank,
        'timeline': accuracy_timeline
    })


@app.route('/api/prediction-outcomes', methods=['GET'])
def get_prediction_outcomes():
    """
    Get detailed prediction outcomes showing predicted vs actual car assignments.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    - limit: Max results (default 100)
    """
    period = request.args.get('period', '24h')
    limit = int(request.args.get('limit', '100'))

    # Query recent outcomes - sort AFTER pivot to ensure proper time ordering
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "dispatch_outcomes")
      |> filter(fn: (r) => r["_field"] == "predicted_eta" or r["_field"] == "actual_wait_time" or r["_field"] == "correct_int" or r["_field"] == "reason")
      |> pivot(rowKey:["_time", "bank", "floor", "direction", "predicted_car", "actual_car", "correct"], columnKey: ["_field"], valueColumn: "_value")
      |> group()
      |> sort(columns: ["_time"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    outcomes = []
    for item in results:
        timestamp = item.get('_time')
        outcomes.append({
            'timestamp': timestamp.isoformat() if hasattr(timestamp, 'isoformat') else str(timestamp),
            'bank': item.get('bank', '0'),
            'floor': item.get('floor', 0),
            'direction': item.get('direction', 'unknown'),
            'predicted_car': item.get('predicted_car', 0),
            'actual_car': item.get('actual_car', 0),
            'correct': item.get('correct', 'false') == 'true',
            'predicted_eta': round(item.get('predicted_eta') or 0, 1),
            'actual_wait_time': round(item.get('actual_wait_time') or 0, 1),
            'reason': item.get('reason') or ''
        })

    # Calculate stats by floor
    by_floor = {}
    for outcome in outcomes:
        floor = outcome['floor']
        if floor not in by_floor:
            by_floor[floor] = {'total': 0, 'correct': 0}
        by_floor[floor]['total'] += 1
        if outcome['correct']:
            by_floor[floor]['correct'] += 1

    # Calculate accuracy by floor
    floor_accuracy = []
    for floor, stats in by_floor.items():
        accuracy = (stats['correct'] / stats['total'] * 100) if stats['total'] > 0 else 0
        floor_accuracy.append({
            'floor': floor,
            'total': stats['total'],
            'correct': stats['correct'],
            'accuracy_pct': round(accuracy, 1)
        })

    floor_accuracy.sort(key=lambda x: x['total'], reverse=True)

    return jsonify({
        'period': period,
        'outcomes': outcomes,
        'by_floor': floor_accuracy[:15]
    })


@app.route('/api/hall-call-wait-time-by-hour', methods=['GET'])
def get_hall_call_wait_time_by_hour():
    """
    Get average hall call wait time by hour of day (local time), broken down by bank.

    Query params:
    - period: Time period (24h, 7d, 30d) - default 7d
    """
    period = request.args.get('period', '7d')

    # Query wait times with timestamps and bank
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "hall_call_served")
      |> filter(fn: (r) => r["_field"] == "wait_time")
      |> keep(columns: ["_time", "_value", "direction", "bank"])
    '''

    results = execute_query(query)

    # Group by hour of day (local time, LOCAL_TIMEZONE env var) and bank
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo(os.environ.get('LOCAL_TIMEZONE', 'UTC'))

    # Structure: {bank: {hour: [wait_times]}}
    bank_hourly_waits = {}

    for item in results:
        timestamp = item.get('_time')
        wait_time = item.get('_value', 0)
        bank = item.get('bank', '0')

        if timestamp and wait_time:
            # Convert to local time
            if hasattr(timestamp, 'astimezone'):
                eastern_time = timestamp.astimezone(eastern)
            else:
                eastern_time = datetime.fromisoformat(str(timestamp).replace('Z', '+00:00')).astimezone(eastern)

            hour = eastern_time.hour

            if bank not in bank_hourly_waits:
                bank_hourly_waits[bank] = {h: [] for h in range(24)}

            bank_hourly_waits[bank][hour].append(wait_time)

    def format_hour_label(hour):
        """Format hour as 12-hour time label."""
        if hour == 0:
            return "12 AM"
        elif hour < 12:
            return f"{hour} AM"
        elif hour == 12:
            return "12 PM"
        else:
            return f"{hour - 12} PM"

    # Calculate averages and format by bank
    by_bank = {}
    for bank, hourly_waits in bank_hourly_waits.items():
        hourly_stats = []
        for hour in range(24):
            waits = hourly_waits[hour]
            if waits:
                avg = sum(waits) / len(waits)
                count = len(waits)
            else:
                avg = 0
                count = 0

            hourly_stats.append({
                'hour': hour,
                'hour_label': format_hour_label(hour),
                'avg_wait_time': round(avg, 1),
                'count': count
            })

        by_bank[bank] = hourly_stats

    return jsonify({
        'period': period,
        'by_bank': by_bank
    })


@app.route('/api/method-accuracy', methods=['GET'])
def get_method_accuracy():
    """
    Get prediction accuracy by method (eta_first, fs) - both initial (0s) and final.
    Counts from actual method_outcomes records (not cumulative stats that reset on restart).

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    """
    period = request.args.get('period', '24h')

    # Count from method_outcomes directly for accurate totals
    # This avoids issues with cumulative stats resetting on predictor restart
    # Query for totals (count)
    total_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "method_outcomes")
      |> filter(fn: (r) => r["_field"] == "correct_int")
      |> group(columns: ["bank", "method", "timing"])
      |> count()
      |> rename(columns: {{_value: "total"}})
    '''

    # Query for correct counts (sum of correct_int which is 0 or 1)
    correct_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "method_outcomes")
      |> filter(fn: (r) => r["_field"] == "correct_int")
      |> group(columns: ["bank", "method", "timing"])
      |> sum()
      |> rename(columns: {{_value: "correct"}})
    '''

    total_results = execute_query(total_query)
    correct_results = execute_query(correct_query)

    # Build lookup for correct counts
    correct_lookup = {}
    for item in correct_results:
        key = (item.get('bank', '0'), item.get('method', ''), item.get('timing', ''))
        correct_lookup[key] = int(item.get('correct', 0))

    results = []
    for item in total_results:
        bank = item.get('bank', '0')
        method = item.get('method', '')
        timing = item.get('timing', '')
        total = int(item.get('total', 0))
        correct = correct_lookup.get((bank, method, timing), 0)
        results.append({
            'bank': bank,
            'method': method,
            'timing': timing,
            'total': total,
            'correct': correct
        })

    # Process by method and timing
    by_method = {
        'eta_first': {
            'initial': {'total': 0, 'correct': 0, 'accuracy_pct': 0},
            'mid': {'total': 0, 'correct': 0, 'accuracy_pct': 0},
            'final': {'total': 0, 'correct': 0, 'accuracy_pct': 0}
        },
        'ml': {
            'initial': {'total': 0, 'correct': 0, 'accuracy_pct': 0},
            'mid': {'total': 0, 'correct': 0, 'accuracy_pct': 0},
            'final': {'total': 0, 'correct': 0, 'accuracy_pct': 0}
        }
    }

    by_bank = {}

    for item in results:
        method = item.get('method', 'unknown')
        timing = item.get('timing', 'initial')
        bank = item.get('bank', '0')
        total = int(item.get('total', 0))
        correct = int(item.get('correct', 0))
        accuracy = round(100.0 * correct / total, 1) if total > 0 else 0

        if method in by_method and timing in ['initial', 'mid', 'final']:
            by_method[method][timing]['total'] += total
            by_method[method][timing]['correct'] += correct

        if bank not in by_bank:
            by_bank[bank] = {}
        if method not in by_bank[bank]:
            by_bank[bank][method] = {}
        by_bank[bank][method][timing] = {
            'total': total,
            'correct': correct,
            'accuracy_pct': accuracy
        }

    # Calculate overall accuracy per method/timing
    for method, timings in by_method.items():
        for timing, data in timings.items():
            if data['total'] > 0:
                data['accuracy_pct'] = round(100.0 * data['correct'] / data['total'], 1)

    return jsonify({
        'period': period,
        'by_method': by_method,
        'by_bank': by_bank
    })


@app.route('/api/elevator-history', methods=['GET'])
def get_elevator_history():
    """
    Get chronological history of elevator events (stops, selections, hall calls).

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    - car_id: Filter by specific car (optional, 'all' or omit for all cars)
    - limit: Max results (default 200)
    """
    period = request.args.get('period', '24h')
    car_filter = request.args.get('car_id', 'all')
    limit = int(request.args.get('limit', '200'))

    # Build car filter condition
    car_condition = ''
    if car_filter and car_filter != 'all':
        car_condition = f' and r["car_id"] == "{car_filter}"'

    # Query 1: Floor stops
    stops_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "floor_stop"{car_condition})
      |> filter(fn: (r) => r["_field"] == "floor")
      |> keep(columns: ["_time", "_value", "car_id", "is_parked"])
    '''

    # Query 2: Floor selections
    selections_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "floor_selection"{car_condition})
      |> filter(fn: (r) => r["_field"] == "floor")
      |> keep(columns: ["_time", "_value", "car_id"])
    '''

    # Query 3: Hall calls served (for correlation)
    hall_calls_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "hall_call_served")
      |> filter(fn: (r) => r["_field"] == "floor" or r["_field"] == "wait_time")
      |> pivot(rowKey:["_time", "bank", "direction"], columnKey: ["_field"], valueColumn: "_value")
      |> keep(columns: ["_time", "floor", "wait_time", "bank", "direction"])
    '''

    # Query 4: Service mode changes (independent service, safe mode, offline)
    service_mode_query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "service_mode_change"{car_condition})
      |> filter(fn: (r) => r["_field"] == "floor")
      |> keep(columns: ["_time", "_value", "car_id", "mode"])
    '''

    stops_results = execute_query(stops_query)
    selections_results = execute_query(selections_query)
    hall_calls_results = execute_query(hall_calls_query)
    service_mode_results = execute_query(service_mode_query)

    # Build lookup for hall calls by floor and approximate time (for correlation)
    # Key: (floor, timestamp_bucket) -> hall_call_info
    hall_calls_lookup = {}
    for hc in hall_calls_results:
        floor = int(hc.get('floor', 0))
        timestamp = hc.get('_time')
        if floor and timestamp:
            # Round timestamp to nearest 30 seconds for fuzzy matching
            ts_epoch = timestamp.timestamp() if hasattr(timestamp, 'timestamp') else 0
            for offset in range(-30, 31, 10):  # Check ±30 seconds in 10s increments
                bucket_key = (floor, int((ts_epoch + offset) / 10) * 10)
                if bucket_key not in hall_calls_lookup:
                    hall_calls_lookup[bucket_key] = {
                        'direction': hc.get('direction', ''),
                        'wait_time': hc.get('wait_time', 0),
                        'bank': hc.get('bank', ''),
                        'timestamp': timestamp
                    }

    # Build lookup for selections by car, floor, and approximate time
    selections_lookup = {}
    for sel in selections_results:
        car_id = sel.get('car_id', '')
        floor = int(sel.get('_value', 0))
        timestamp = sel.get('_time')
        if car_id and floor and timestamp:
            ts_epoch = timestamp.timestamp() if hasattr(timestamp, 'timestamp') else 0
            # Selection should precede the stop, so look ahead
            for offset in range(0, 120, 10):  # Check up to 2 minutes ahead
                bucket_key = (car_id, floor, int((ts_epoch + offset) / 10) * 10)
                if bucket_key not in selections_lookup:
                    selections_lookup[bucket_key] = {
                        'timestamp': timestamp
                    }

    # Process stops and correlate with hall calls and selections
    events = []

    # Determine bank for a car
    def get_bank(car_id):
        try:
            return 1 if int(car_id) <= 3 else 2
        except (ValueError, TypeError):
            return 1

    for stop in stops_results:
        car_id = stop.get('car_id', '')
        floor = int(stop.get('_value', 0))
        timestamp = stop.get('_time')
        is_parked = stop.get('is_parked', 'False') == 'True'

        if not car_id or not floor or not timestamp:
            continue

        ts_epoch = timestamp.timestamp() if hasattr(timestamp, 'timestamp') else 0
        bank = get_bank(car_id)

        # Determine stop reason
        reason = 'Unknown'
        details = ''
        hall_call_info = None
        selection_info = None

        # Check for hall call correlation
        bucket_key = (floor, int(ts_epoch / 10) * 10)
        if bucket_key in hall_calls_lookup:
            hc = hall_calls_lookup[bucket_key]
            # Verify bank matches
            if str(hc.get('bank', '')) == str(bank):
                hall_call_info = hc
                direction = hc.get('direction', '')
                wait_time = hc.get('wait_time', 0)
                arrow = '↑' if direction == 'up' else '↓' if direction == 'down' else ''
                reason = f'Hall call {arrow}'
                if wait_time:
                    details = f'{int(wait_time)}s wait'

        # Check for selection correlation (if not already a hall call)
        if not hall_call_info:
            sel_key = (car_id, floor, int(ts_epoch / 10) * 10)
            if sel_key in selections_lookup:
                selection_info = selections_lookup[sel_key]
                reason = 'Cabin select'

        # Check for parking (explicit flag or parking floor without other attribution)
        if is_parked:
            reason = 'Parked'
            details = ''
        elif reason == 'Unknown' and floor in PARKING_FLOORS:
            reason = 'Parking'
            details = 'returned to parking floor'

        events.append({
            'timestamp': timestamp.isoformat() if hasattr(timestamp, 'isoformat') else str(timestamp),
            'car_id': car_id,
            'event_type': 'stop',
            'floor': floor,
            'reason': reason,
            'details': details,
            'is_parked': is_parked
        })

    # Add selection events (separate from stop correlation)
    for sel in selections_results:
        car_id = sel.get('car_id', '')
        floor = int(sel.get('_value', 0))
        timestamp = sel.get('_time')

        if not car_id or not floor or not timestamp:
            continue

        events.append({
            'timestamp': timestamp.isoformat() if hasattr(timestamp, 'isoformat') else str(timestamp),
            'car_id': car_id,
            'event_type': 'selection',
            'floor': floor,
            'reason': 'Cabin button',
            'details': '',
            'is_parked': False
        })

    # Add service mode change events (independent / safe mode / offline transitions)
    MODE_LABELS = {
        'independent': ('Entered Independent Service', 'service_mode'),
        'normal': ('Returned to Normal Service', 'service_mode'),
        'safe_mode': ('Entered Safe Mode', 'service_mode'),
        'operational': ('Returned to Operational', 'service_mode'),
        'maintenance': ('Entered Maintenance', 'service_mode'),
        'maintenance_cleared': ('Exited Maintenance', 'service_mode'),
        'watchdog': ('Watchdog Activated (FD WDOG)', 'service_mode'),
        'watchdog_cleared': ('Watchdog Cleared', 'service_mode'),
        'offline': ('Went Offline', 'service_mode'),
        'online': ('Came Online', 'service_mode'),
    }
    for sm in service_mode_results:
        car_id = sm.get('car_id', '')
        floor_val = sm.get('_value', 0)
        try:
            floor = int(floor_val) if floor_val else None
        except (ValueError, TypeError):
            floor = None
        timestamp = sm.get('_time')
        mode = sm.get('mode', '')
        if not car_id or not timestamp or mode not in MODE_LABELS:
            continue
        label, _ = MODE_LABELS[mode]
        events.append({
            'timestamp': timestamp.isoformat() if hasattr(timestamp, 'isoformat') else str(timestamp),
            'car_id': car_id,
            'event_type': 'service_mode',
            'mode': mode,
            'floor': floor or 0,
            'reason': label,
            'details': '',
            'is_parked': False
        })

    # Sort by timestamp descending (newest first)
    events.sort(key=lambda x: x['timestamp'], reverse=True)

    # Apply limit
    events = events[:limit]

    # Calculate summary stats
    stop_count = len([e for e in events if e['event_type'] == 'stop'])
    selection_count = len([e for e in events if e['event_type'] == 'selection'])
    hall_call_count = len([e for e in events if 'Hall call' in e.get('reason', '')])
    parked_count = len([e for e in events if e.get('is_parked', False) or 'Parking' in e.get('reason', '')])
    service_mode_count = len([e for e in events if e['event_type'] == 'service_mode'])

    return jsonify({
        'period': period,
        'car_filter': car_filter,
        'events': events,
        'summary': {
            'total_events': len(events),
            'stops': stop_count,
            'selections': selection_count,
            'hall_calls': hall_call_count,
            'parked': parked_count,
            'service_mode': service_mode_count
        }
    })


@app.route('/api/method-outcomes', methods=['GET'])
def get_method_outcomes():
    """
    Get prediction outcomes by method showing initial and final predictions.

    Query params:
    - period: Time period (1h, 24h, 7d, 30d) - default 24h
    - limit: Max results (default 50)
    """
    period = request.args.get('period', '24h')
    limit = int(request.args.get('limit', '50'))

    # Query recent method outcomes - pivot by method, timing, and field
    query = f'''
    from(bucket: "{INFLUXDB_BUCKET}")
      |> range(start: -{period})
      |> filter(fn: (r) => r["_measurement"] == "method_outcomes")
      |> filter(fn: (r) => r["_field"] == "correct_int" or r["_field"] == "predicted_car" or r["_field"] == "first_correct_window" or r["_field"] == "override_triggered" or r["_field"] == "override_car" or r["_field"] == "initial_eta" or r["_field"] == "eta_at_2s" or r["_field"] == "eta_at_2s_error" or r["_field"] == "mid_eta" or r["_field"] == "mid_window" or r["_field"] == "mid_eta_error" or r["_field"] == "final_eta" or r["_field"] == "actual_wait_time" or r["_field"] == "initial_eta_error" or r["_field"] == "final_eta_error" or r["_field"] == "final_window" or r["_field"] == "actual_remaining_at_final" or r["_field"] == "final_eta_error_corrected" or r["_field"] == "alert_count")
      |> pivot(rowKey:["_time", "bank", "floor", "direction", "actual_car"], columnKey: ["method", "timing", "_field"], valueColumn: "_value")
      |> group()
      |> sort(columns: ["_time"], desc: true)
      |> limit(n: {limit})
    '''

    results = execute_query(query)

    outcomes = []
    for item in results:
        timestamp = item.get('_time')
        outcome = {
            'timestamp': timestamp.isoformat() if hasattr(timestamp, 'isoformat') else str(timestamp),
            'bank': item.get('bank', '0'),
            'floor': item.get('floor', '0'),
            'direction': item.get('direction', ''),
            'actual_car': item.get('actual_car', ''),
            # Initial predictions (0s)
            'eta_first_initial': item.get('eta_first_initial_predicted_car'),
            'eta_first_initial_correct': bool(item.get('eta_first_initial_correct_int', 0)) if item.get('eta_first_initial_correct_int') is not None else None,
            # Final predictions
            'eta_first_final': item.get('eta_first_final_predicted_car'),
            'eta_first_final_correct': bool(item.get('eta_first_final_correct_int', 0)) if item.get('eta_first_final_correct_int') is not None else None,
            # First correct window per method (-1 = never correct, null = not tracked)
            'eta_first_first_correct': item.get('eta_first_initial_first_correct_window'),
            # Override info
            'override_triggered': bool(item.get('eta_first_initial_override_triggered', 0)),
            'override_car': int(item.get('eta_first_initial_override_car', 0)) if item.get('eta_first_initial_override_car') else None,
            # ETA tracking
            'initial_eta': item.get('eta_first_initial_initial_eta'),
            'eta_at_2s': item.get('eta_first_initial_eta_at_2s'),
            'eta_at_2s_error': item.get('eta_first_initial_eta_at_2s_error'),
            'mid_eta': item.get('eta_first_mid_mid_eta'),
            'mid_window': item.get('eta_first_mid_mid_window'),
            'mid_eta_error': item.get('eta_first_mid_mid_eta_error'),
            'final_eta': item.get('eta_first_final_final_eta'),
            'actual_wait_time': item.get('eta_first_initial_actual_wait_time'),
            'initial_eta_error': item.get('eta_first_initial_initial_eta_error'),
            'final_eta_error': item.get('eta_first_final_final_eta_error'),
            # Corrected ETA error (compares final ETA to remaining time, not total)
            'final_window': item.get('eta_first_final_final_window'),
            'actual_remaining_at_final': item.get('eta_first_final_actual_remaining_at_final'),
            'final_eta_error_corrected': item.get('eta_first_final_final_eta_error_corrected'),
            # Mid prediction info
            'eta_first_mid': item.get('eta_first_mid_predicted_car'),
            'eta_first_mid_correct': bool(item.get('eta_first_mid_correct_int', 0)) if item.get('eta_first_mid_correct_int') is not None else None,
            # ML predictions (experimental)
            'ml_initial': item.get('ml_initial_predicted_car'),
            'ml_initial_correct': bool(item.get('ml_initial_correct_int', 0)) if item.get('ml_initial_correct_int') is not None else None,
            'ml_final': item.get('ml_final_predicted_car'),
            'ml_final_correct': bool(item.get('ml_final_correct_int', 0)) if item.get('ml_final_correct_int') is not None else None,
            'ml_first_correct': item.get('ml_initial_first_correct_window'),
            # Alerts that occurred during tracking
            'alert_count': int(item.get('eta_first_initial_alert_count', 0)) if item.get('eta_first_initial_alert_count') else 0,
        }
        outcomes.append(outcome)

    return jsonify({
        'period': period,
        'outcomes': outcomes,
        'count': len(outcomes)
    })


@app.route('/api/prediction-detail', methods=['GET'])
def get_prediction_detail():
    """
    Get detailed prediction analysis for a specific hall call.
    Reads from dispatch_decisions.jsonl.

    Query params:
    - id: (optional) Short hex ID (6 chars) - if provided, looks up by ID only
    - timestamp: ISO timestamp of the prediction
    - floor: Floor number
    - direction: up/down
    - bank: (optional) Bank number for disambiguation when same floor/direction exists in multiple banks
    """
    import os
    from datetime import datetime as dt

    decisions_path = "/data/predictor/dispatch_decisions.jsonl"

    if not os.path.exists(decisions_path):
        return jsonify({'error': 'Decision log not found'}), 404

    # Check for ID-based lookup first
    pred_id = request.args.get('id', '').strip().lstrip('#').upper()
    if pred_id and len(pred_id) == 6:
        # ID lookup - search for matching decision by hex ID
        matching_decision = None
        try:
            with open(decisions_path, 'r') as f:
                for line in f:
                    try:
                        decision = json.loads(line)
                        # Generate ID from timestamp (same as frontend)
                        ts = decision.get('timestamp', 0)
                        decision_id = format(int(ts * 1000), 'x')[-6:].upper()
                        if decision_id == pred_id:
                            matching_decision = decision
                            break  # Exact match found
                    except:
                        continue
        except Exception as e:
            return jsonify({'error': f'Error reading decisions: {e}'}), 500

        if not matching_decision:
            return jsonify({'error': f'Decision with ID #{pred_id} not found'}), 404

        # Generate analysis narrative
        analysis = generate_prediction_analysis(matching_decision)

        return jsonify({
            'decision': matching_decision,
            'analysis': analysis
        })

    # Fall back to timestamp/floor/direction lookup
    timestamp_str = request.args.get('timestamp')
    floor = request.args.get('floor')
    direction = request.args.get('direction')
    bank = request.args.get('bank')  # Optional bank filter

    if not all([timestamp_str, floor, direction]):
        return jsonify({'error': 'Missing required parameters (need id OR timestamp+floor+direction)'}), 400

    # Parse target timestamp
    try:
        target_time = dt.fromisoformat(timestamp_str.replace('Z', '+00:00'))
        target_ts = target_time.timestamp()
    except:
        return jsonify({'error': 'Invalid timestamp format'}), 400

    target_floor = int(floor)
    target_bank = int(bank) if bank else None

    # Search for matching decision
    # The outcome timestamp (from InfluxDB) is when the outcome was recorded,
    # which can be up to several minutes AFTER the prediction was made.
    # Search backwards from the outcome time with a generous window.
    matching_decision = None
    best_time_diff = float('inf')
    try:
        with open(decisions_path, 'r') as f:
            for line in f:
                try:
                    decision = json.loads(line)
                    # Match floor and direction
                    if (decision.get('floor') == target_floor and
                        decision.get('direction') == direction):
                        # If bank filter provided, also match bank
                        if target_bank is not None and decision.get('bank') != target_bank:
                            continue
                        time_diff = target_ts - decision.get('timestamp', 0)
                        # Prediction should be BEFORE the outcome (time_diff > 0)
                        # and within 60 minutes (long waits possible with independent service)
                        if 0 <= time_diff < 3600 and time_diff < best_time_diff:
                            best_time_diff = time_diff
                            matching_decision = decision
                        # Also accept exact matches or very close (within 5s either way)
                        elif abs(time_diff) < 5 and abs(time_diff) < best_time_diff:
                            best_time_diff = abs(time_diff)
                            matching_decision = decision
                except:
                    continue
    except Exception as e:
        return jsonify({'error': f'Error reading decisions: {e}'}), 500

    if not matching_decision:
        return jsonify({'error': 'Decision not found'}), 404

    # Generate analysis narrative
    analysis = generate_prediction_analysis(matching_decision)

    return jsonify({
        'decision': matching_decision,
        'analysis': analysis
    })


def generate_prediction_analysis(decision: dict) -> dict:
    """Generate a narrative analysis of a prediction decision."""
    floor = decision.get('floor')
    direction = decision.get('direction')
    actual_car = decision.get('actual_car')
    window_predictions = decision.get('window_predictions', {})

    analysis = {
        'summary': '',
        'windows': [],
        'state_changes': [],
        'root_cause': '',
        'key_insight': ''
    }

    if not window_predictions:
        return analysis

    # Sort windows
    sorted_windows = sorted(window_predictions.keys(), key=lambda x: int(x))

    # Analyze each window
    initial_prediction = None
    final_prediction = None
    prediction_changed_at = None
    first_correct_at = None  # Track when prediction first became correct

    for i, window_key in enumerate(sorted_windows):
        window = window_predictions[window_key]
        window_seconds = int(window_key)
        predicted_car = window.get('predicted_car')
        correct = window.get('correct', False)
        car_states = window.get('car_states', {})
        scoring = window.get('scoring_breakdown', {})

        if i == 0:
            initial_prediction = predicted_car
        final_prediction = predicted_car

        # Track prediction changes
        if i > 0:
            prev_window = window_predictions[sorted_windows[i-1]]
            if predicted_car != prev_window.get('predicted_car') and prediction_changed_at is None:
                prediction_changed_at = window_seconds

        # Track first correct prediction
        if predicted_car == actual_car and first_correct_at is None:
            first_correct_at = window_seconds

        # Get ETA-first prediction for this window
        eta_first_predicted_car = window.get('eta_first_predicted_car')
        eta_first_predicted_eta = window.get('eta_first_predicted_eta')
        predicted_eta = window.get('predicted_eta')
        eta_breakdown = window.get('eta_breakdown')  # Detailed ETA calculation breakdown

        # Extract confidence - first from window, then from eta_breakdown
        confidence = window.get('confidence')
        if confidence is None and eta_breakdown:
            confidence = eta_breakdown.get('confidence')

        # Build window analysis
        window_analysis = {
            'window_seconds': window_seconds,
            # ETA-first (published)
            'predicted_car': predicted_car,
            'predicted_eta': predicted_eta,
            'correct': correct,
            'reason': window.get('reason', ''),
            'confidence': confidence,
            # ETA calculation breakdown for predicted car
            'eta_breakdown': eta_breakdown,
            # ETA-first prediction
            'eta_first_predicted_car': eta_first_predicted_car,
            'eta_first_predicted_eta': eta_first_predicted_eta,
            'eta_first_correct': eta_first_predicted_car == actual_car if eta_first_predicted_car else None,
            # Hall calls active at this window
            'hall_calls_up': window.get('hall_calls_up', []),
            'hall_calls_down': window.get('hall_calls_down', []),
            'cars': []
        }

        # Analyze each car
        for car_id in sorted(car_states.keys(), key=lambda x: int(x)):
            car_state = car_states[car_id]
            car_score = scoring.get(car_id, {})

            car_floor = car_state.get('floor', '?')
            motion = car_state.get('motion', 'unknown')
            svc_dir = car_state.get('service_direction', 'none')
            selections = car_state.get('selections', [])
            is_parking = car_state.get('is_parking', False)

            # Build state description
            state_parts = []
            if motion == 'stopped':
                if svc_dir and svc_dir != 'none':
                    state_parts.append(f"serving {svc_dir}")
                elif is_parking:
                    state_parts.append("parked")
                else:
                    state_parts.append("idle")
            else:
                dir_str = car_state.get('direction', '')
                state_parts.append(f"moving {dir_str}" if dir_str else "moving")

            if selections:
                state_parts.append(f"{len(selections)} selections")

            # Calculate distance
            distance = abs(car_floor - floor) if isinstance(car_floor, int) else None

            # Build "why" explanation
            why_parts = []
            eta_score = car_score.get('total_score', 0)

            if int(car_id) == predicted_car:
                why_parts.append("✓ PICKED")

            if distance == 0:
                why_parts.append("at call floor")
            elif distance is not None:
                why_parts.append(f"{distance} floors away")

            # The scoring_breakdown per car IS the ETA breakdown (from score_car_eta)
            # It contains: travel, stops, arrival, total, total_score, etc.
            eta_first_eta_val = car_score.get('total')
            # Use the full car_score as breakdown if it has ETA breakdown fields (travel, total, etc.)
            car_eta_breakdown = car_score if car_score.get('travel') or car_score.get('total') else car_score.get('eta_breakdown')

            window_analysis['cars'].append({
                'car_id': int(car_id),
                'floor': car_floor,
                'state': ', '.join(state_parts),
                'motion': motion,
                'direction': car_state.get('direction'),  # Travel direction
                'service_direction': svc_dir,             # Service direction (which way car is serving)
                'door': car_state.get('door'),            # Door state (open, closed, opening, closing)
                'selections': selections,                  # In-cabin floor selections
                'is_parking': is_parking,
                'distance': distance,
                'eta_score': round(eta_score, 1),
                'eta_first_eta': round(eta_first_eta_val, 1) if eta_first_eta_val is not None else None,
                'eta_breakdown': car_eta_breakdown,
                'why': ' | '.join(why_parts) if why_parts else f"ETA:{round(eta_score, 1)}",
                'is_predicted': int(car_id) == predicted_car
            })

        analysis['windows'].append(window_analysis)

    # Detect state changes between windows
    if len(sorted_windows) >= 2:
        first_states = window_predictions[sorted_windows[0]].get('car_states', {})
        for window_key in sorted_windows[1:]:
            later_states = window_predictions[window_key].get('car_states', {})
            for car_id in first_states:
                if car_id in later_states:
                    first = first_states[car_id]
                    later = later_states[car_id]

                    changes = []
                    if first.get('floor') != later.get('floor'):
                        changes.append(f"floor: F{first.get('floor')} → F{later.get('floor')}")
                    if first.get('service_direction') != later.get('service_direction'):
                        changes.append(f"service_direction: {first.get('service_direction', 'none')} → {later.get('service_direction', 'none')}")
                    if first.get('motion') != later.get('motion'):
                        changes.append(f"motion: {first.get('motion')} → {later.get('motion')}")

                    if changes:
                        analysis['state_changes'].append({
                            'car_id': int(car_id),
                            'window': int(window_key),
                            'changes': changes
                        })

    # Generate summary
    if initial_prediction == actual_car:
        analysis['summary'] = f"All methods correctly predicted Car {actual_car} from the start."
        analysis['root_cause'] = "Prediction was correct from 0s - car state was clear."
    elif first_correct_at is not None:
        # Use first_correct_at (when we got the right answer) not prediction_changed_at (when prediction first changed)
        analysis['summary'] = f"Initial prediction (Car {initial_prediction}) was wrong. Corrected to Car {actual_car} at {first_correct_at}s."

        # Find what changed leading up to the correct prediction
        change_reasons = []
        for sc in analysis['state_changes']:
            if sc['car_id'] == actual_car and sc['window'] <= first_correct_at:
                change_reasons.extend(sc['changes'])

        if change_reasons:
            analysis['root_cause'] = f"Car {actual_car} state changed: {'; '.join(change_reasons)}"
        else:
            analysis['root_cause'] = f"TKE had dispatched Car {actual_car} but the commitment wasn't visible at 0s."

        analysis['key_insight'] = "Initial predictions fail when TKE has made a dispatch decision internally but hasn't yet broadcast the commitment via service_direction."
    else:
        analysis['summary'] = f"Predicted Car {final_prediction}, actual was Car {actual_car}."
        analysis['root_cause'] = "Prediction did not match actual dispatch."

    return analysis


# =============================================================================
# Per-Car Timing (for ETA model)
# =============================================================================

@app.route('/api/car-timing', methods=['GET'])
def get_car_timing():
    """
    Get per-car timing parameters from InfluxDB for ETA calculations.
    Used by the web UI to display the timing table in the ETA model view.

    Query params:
        bank: Bank number (default: 1)
        hours: Hours of data to average (default: 24)
    """
    bank = request.args.get('bank', 1, type=int)
    hours = request.args.get('hours', 24, type=int)

    bank_cars = {1: [1, 2, 3], 2: [4]}
    cars = bank_cars.get(bank, [1, 2, 3])

    result = {
        "bank": bank,
        "cars": {},
        "defaults": {
            "travel_time_per_floor": 1.32,
            "aligning_time": 1.5,
            "door_locked_time": 2.5,
            "avg_dwell_time": 12.0,
            "deceleration_time": 5.9,
        },
        "hours": hours,
    }

    try:
        # Query travel time per floor (from trip avg_speed)
        travel_query = f'''
        from(bucket: "{INFLUXDB_BUCKET}")
            |> range(start: -{hours}h)
            |> filter(fn: (r) => r._measurement == "trip")
            |> filter(fn: (r) => r._field == "avg_speed")
            |> group(columns: ["car_id"])
            |> mean()
        '''
        travel_results = execute_query(travel_query)
        travel_by_car = {}
        for r in travel_results:
            car_id = r.get("car_id", "0")
            val = r.get("value")
            if val and float(val) > 0:
                travel_by_car[str(car_id)] = round(60.0 / float(val), 3)

        # Query state durations for each timing metric
        state_metrics = {
            "aligning": "aligning_time",
            "door_locked": "door_locked_time",
        }

        state_by_car = {}  # {car_id: {metric: value}}
        for state_name, metric_key in state_metrics.items():
            # Two-pass: raw mean, then exclude outliers > 3x mean
            raw_query = f'''
            from(bucket: "{INFLUXDB_BUCKET}")
                |> range(start: -{hours}h)
                |> filter(fn: (r) => r._measurement == "state_duration")
                |> filter(fn: (r) => r.state == "{state_name}")
                |> filter(fn: (r) => r._field == "duration")
                |> filter(fn: (r) => r._value > 0.0)
                |> group(columns: ["car_id"])
                |> mean()
            '''
            raw_means = {}
            for r in execute_query(raw_query):
                car_id = str(r.get("car_id", "0"))
                val = r.get("value")
                if val is not None and float(val) > 0:
                    raw_means[car_id] = float(val)

            for car_id, raw_mean in raw_means.items():
                cap = raw_mean * 3.0
                filtered_query = f'''
                from(bucket: "{INFLUXDB_BUCKET}")
                    |> range(start: -{hours}h)
                    |> filter(fn: (r) => r._measurement == "state_duration")
                    |> filter(fn: (r) => r.state == "{state_name}")
                    |> filter(fn: (r) => r._field == "duration")
                    |> filter(fn: (r) => r._value > 0.0 and r._value <= {cap})
                    |> filter(fn: (r) => r.car_id == "{car_id}")
                    |> mean()
                '''
                for r in execute_query(filtered_query):
                    val = r.get("value")
                    if val is not None and float(val) > 0:
                        if car_id not in state_by_car:
                            state_by_car[car_id] = {}
                        state_by_car[car_id][metric_key] = round(float(val), 2)

        # Avg dwell time from 'stopped' state P60 (3-60s filter, minus door_close_time)
        # The 'stopped' state captures the full time from car stopping to departing
        dwell_query = f'''
        from(bucket: "{INFLUXDB_BUCKET}")
            |> range(start: -{hours}h)
            |> filter(fn: (r) => r._measurement == "state_duration")
            |> filter(fn: (r) => r.state == "stopped")
            |> filter(fn: (r) => r._field == "duration")
            |> filter(fn: (r) => r._value >= 3.0 and r._value <= 60.0)
            |> group(columns: ["car_id"])
            |> quantile(q: 0.6)
        '''
        for r in execute_query(dwell_query):
            car_id = str(r.get("car_id", "0"))
            val = r.get("value")
            if val is not None and float(val) > 0:
                if car_id not in state_by_car:
                    state_by_car[car_id] = {}
                # Subtract door_close_time since predictor adds it separately
                door_close = state_by_car.get(car_id, {}).get("door_locked_time", 2.5)
                state_by_car[car_id]["avg_dwell_time"] = round(max(3.0, float(val) - door_close), 2)

        # Deceleration = slowing + leveling combined
        decel_query = f'''
        from(bucket: "{INFLUXDB_BUCKET}")
            |> range(start: -{hours}h)
            |> filter(fn: (r) => r._measurement == "state_duration")
            |> filter(fn: (r) => r.state == "slowing" or r.state == "leveling")
            |> filter(fn: (r) => r._field == "duration")
            |> group(columns: ["car_id", "state"])
            |> mean()
        '''
        decel_results = execute_query(decel_query)
        decel_by_car = {}  # {car_id: {"slowing": val, "leveling": val}}
        for r in decel_results:
            car_id = str(r.get("car_id", "0"))
            state_name = r.get("state", "")
            val = r.get("value")
            if val is not None and float(val) > 0:
                if car_id not in decel_by_car:
                    decel_by_car[car_id] = {}
                decel_by_car[car_id][state_name] = float(val)
        for car_id, durations in decel_by_car.items():
            total = sum(durations.values())
            if total > 0:
                if car_id not in state_by_car:
                    state_by_car[car_id] = {}
                state_by_car[car_id]["deceleration_time"] = round(total, 2)

        # Query linear travel model: duration vs floors for linear regression
        # Model: duration = accel_overhead + linear_speed × floors
        linear_query = f'''
        from(bucket: "{INFLUXDB_BUCKET}")
            |> range(start: -7d)
            |> filter(fn: (r) => r._measurement == "trip")
            |> filter(fn: (r) => r._field == "trip_duration" or r._field == "floors_traveled")
            |> pivot(rowKey: ["_time", "car_id"], columnKey: ["_field"], valueColumn: "_value")
            |> filter(fn: (r) => r.trip_duration > 0 and r.floors_traveled >= 1 and r.trip_duration < 60)
        '''
        linear_results = execute_query(linear_query)
        car_trips = {}  # {car_id: [(floors, duration), ...]}
        all_trips = []
        for r in linear_results:
            car_id = str(r.get("car_id", "0"))
            floors = r.get("floors_traveled")
            duration = r.get("trip_duration")
            if floors and duration:
                floors = int(floors)
                if car_id not in car_trips:
                    car_trips[car_id] = []
                car_trips[car_id].append((floors, duration))
                all_trips.append((floors, duration))

        # Fit linear model per car and compute travel samples
        linear_by_car = {}  # {car_id: {"accel_overhead": s, "linear_speed": s/fl}}
        samples_by_car = {}  # {car_id: {floors: time_per_floor}}
        for car_id, trips in car_trips.items():
            if len(trips) < 20:
                continue
            # Ordinary least squares: y = a + b*x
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
            if 0.5 < linear_speed < 2.0 and 0 < accel_overhead < 10:
                linear_by_car[car_id] = {
                    "accel_overhead": round(accel_overhead, 2),
                    "linear_speed": round(linear_speed, 3),
                }
            # Compute sample travel times at 1, 10, 20, 30, 40 floors
            samples_by_car[car_id] = {}
            for sample_floors in [1, 10, 20, 30, 40]:
                nearby = [d / f for f, d in trips if abs(f - sample_floors) <= 2 and f > 0]
                if nearby:
                    samples_by_car[car_id][sample_floors] = round(sum(nearby) / len(nearby), 2)

        # Global linear model
        global_linear = None
        global_samples = {}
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
                    global_linear = {
                        "accel_overhead": round(accel_overhead, 2),
                        "linear_speed": round(linear_speed, 3),
                    }
            for sample_floors in [1, 10, 20, 30, 40]:
                nearby = [d / f for f, d in all_trips if abs(f - sample_floors) <= 2 and f > 0]
                if nearby:
                    global_samples[sample_floors] = round(sum(nearby) / len(nearby), 2)

        # Add linear model to result
        result["linear_model"] = {
            "per_car": linear_by_car,
            "global": global_linear,
            "defaults": {"accel_overhead": 2.88, "linear_speed": 0.894},
        }
        result["travel_samples"] = {
            "per_car": samples_by_car,
            "global": global_samples,
        }

        # Build per-car result
        for car_id in [str(c) for c in cars]:
            car_data = {}
            if car_id in travel_by_car:
                car_data["travel_time_per_floor"] = travel_by_car[car_id]
            if car_id in state_by_car:
                car_data.update(state_by_car[car_id])
            if car_data:
                result["cars"][car_id] = car_data

        # Query per-floor dwell times per car
        dwell_query = f'''
        from(bucket: "{INFLUXDB_BUCKET}")
            |> range(start: -{hours}h)
            |> filter(fn: (r) => r._measurement == "state_duration")
            |> filter(fn: (r) => r.state == "door_open")
            |> filter(fn: (r) => r._field == "duration")
            |> group(columns: ["car_id", "floor"])
            |> mean()
        '''
        dwell_results = execute_query(dwell_query)
        dwell_by_car = {}  # {car_id: {floor: dwell_time}}
        for r in dwell_results:
            car_id = str(r.get("car_id", "0"))
            floor = r.get("floor", "0")
            val = r.get("value")
            if val is not None and float(val) > 0:
                if car_id not in dwell_by_car:
                    dwell_by_car[car_id] = {}
                dwell_by_car[car_id][str(floor)] = round(float(val), 1)

        # Add dwell_by_floor to each car
        for car_id in [str(c) for c in cars]:
            if car_id in dwell_by_car:
                if car_id not in result["cars"]:
                    result["cars"][car_id] = {}
                result["cars"][car_id]["dwell_by_floor"] = dwell_by_car[car_id]

    except Exception as e:
        print(f"Error in /api/car-timing: {e}")
        import traceback
        traceback.print_exc()
        result["error"] = str(e)

    return jsonify(result)


# =============================================================================
# Success Metrics (5s before service)
# =============================================================================

@app.route('/api/success-metrics', methods=['GET'])
def get_success_metrics():
    """
    Get success metrics focused on prediction accuracy at 5s before service
    and ETA accuracy.

    Query params:
        period: Time period (1h, 24h, 7d, 30d) - default 24h
        limit: Max outcomes to return (default 50)
    """
    period = request.args.get('period', '24h')
    limit = int(request.args.get('limit', '50'))

    result = {
        "period": period,
        "summary": {
            "total": 0,
            "correct_at_5s": 0,
            "fast_calls": 0,
            "normal_calls": 0,
            "fast_correct": 0,
            "normal_correct": 0,
        },
        "eta_accuracy": {
            "mean_error": None,
            "median_error": None,
            "within_5s": 0,
            "within_10s": 0,
            "overestimates": 0,
            "underestimates": 0,
        },
        "by_bank": {},
        "outcomes": [],
    }

    try:
        # Query dispatch_outcomes with new success metrics
        query = f'''
        from(bucket: "{INFLUXDB_BUCKET}")
          |> range(start: -{period})
          |> filter(fn: (r) => r["_measurement"] == "dispatch_outcomes")
          |> filter(fn: (r) => r["_field"] == "correct_at_5s_before" or r["_field"] == "is_fast_call" or r["_field"] == "eta_at_5s_before" or r["_field"] == "eta_error_at_5s" or r["_field"] == "service_minus_5s_window" or r["_field"] == "actual_wait_time" or r["_field"] == "predicted_eta" or r["_field"] == "initial_eta_error" or r["_field"] == "correct_int")
          |> pivot(rowKey:["_time", "bank", "floor", "direction", "predicted_car", "actual_car"], columnKey: ["_field"], valueColumn: "_value")
          |> group()
          |> sort(columns: ["_time"], desc: true)
          |> limit(n: {limit * 2})
        '''

        outcomes_data = execute_query(query)

        eta_errors = []
        outcomes = []

        for item in outcomes_data:
            timestamp = item.get('_time')
            bank = item.get('bank', '1')

            correct_at_5s = bool(item.get('correct_at_5s_before', 0))
            is_fast = bool(item.get('is_fast_call', 0))
            eta_error = item.get('eta_error_at_5s')
            eta_at_5s = item.get('eta_at_5s_before')
            actual_wait = item.get('actual_wait_time')
            predicted_eta = item.get('predicted_eta')
            initial_error = item.get('initial_eta_error')
            window_5s = item.get('service_minus_5s_window')
            correct_final = bool(item.get('correct_int', 0))

            # Update summary
            result["summary"]["total"] += 1
            if correct_at_5s:
                result["summary"]["correct_at_5s"] += 1
            if is_fast:
                result["summary"]["fast_calls"] += 1
                if correct_at_5s:
                    result["summary"]["fast_correct"] += 1
            else:
                result["summary"]["normal_calls"] += 1
                if correct_at_5s:
                    result["summary"]["normal_correct"] += 1

            # Update ETA accuracy stats
            if eta_error is not None:
                eta_errors.append(float(eta_error))
                if abs(float(eta_error)) <= 5:
                    result["eta_accuracy"]["within_5s"] += 1
                if abs(float(eta_error)) <= 10:
                    result["eta_accuracy"]["within_10s"] += 1
                if float(eta_error) > 0:
                    result["eta_accuracy"]["overestimates"] += 1
                elif float(eta_error) < 0:
                    result["eta_accuracy"]["underestimates"] += 1

            # Update per-bank stats
            if bank not in result["by_bank"]:
                result["by_bank"][bank] = {"total": 0, "correct": 0, "fast": 0, "normal": 0}
            result["by_bank"][bank]["total"] += 1
            if correct_at_5s:
                result["by_bank"][bank]["correct"] += 1
            if is_fast:
                result["by_bank"][bank]["fast"] += 1
            else:
                result["by_bank"][bank]["normal"] += 1

            # Add to outcomes list (limited)
            if len(outcomes) < limit:
                outcomes.append({
                    "timestamp": timestamp.isoformat() if hasattr(timestamp, 'isoformat') else str(timestamp),
                    "bank": bank,
                    "floor": item.get('floor', '0'),
                    "direction": item.get('direction', ''),
                    "predicted_car": item.get('predicted_car', ''),
                    "actual_car": item.get('actual_car', ''),
                    "correct_at_5s": correct_at_5s,
                    "correct_final": correct_final,
                    "is_fast": is_fast,
                    "eta_at_5s": round(float(eta_at_5s), 1) if eta_at_5s is not None else None,
                    "eta_error_at_5s": round(float(eta_error), 1) if eta_error is not None else None,
                    "actual_wait": round(float(actual_wait), 1) if actual_wait is not None else None,
                    "initial_eta": round(float(predicted_eta), 1) if predicted_eta is not None else None,
                    "initial_error": round(float(initial_error), 1) if initial_error is not None else None,
                    "window_5s": int(window_5s) if window_5s is not None else None,
                })

        # Calculate ETA accuracy summary
        if eta_errors:
            eta_errors.sort()
            result["eta_accuracy"]["mean_error"] = round(sum(eta_errors) / len(eta_errors), 1)
            mid = len(eta_errors) // 2
            if len(eta_errors) % 2 == 0:
                result["eta_accuracy"]["median_error"] = round((eta_errors[mid-1] + eta_errors[mid]) / 2, 1)
            else:
                result["eta_accuracy"]["median_error"] = round(eta_errors[mid], 1)

        result["outcomes"] = outcomes

    except Exception as e:
        print(f"Error in /api/success-metrics: {e}")
        import traceback
        traceback.print_exc()
        result["error"] = str(e)

    return jsonify(result)


# =============================================================================
# Main
# =============================================================================

if __name__ == '__main__':
    print("=" * 60)
    print("Elevator Analytics API")
    print("=" * 60)
    print(f"InfluxDB: {INFLUXDB_URL}")
    print(f"Organization: {INFLUXDB_ORG}")
    print(f"Bucket: {INFLUXDB_BUCKET}")
    print("=" * 60)
    print("\nStarting API server on port 5000...")

    app.run(host='0.0.0.0', port=5000, debug=False)
