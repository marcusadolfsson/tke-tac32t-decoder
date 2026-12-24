#!/usr/bin/env python3
"""
Signage Feed — Per-floor MQTT aggregator for digital signage displays.

Subscribes to existing MQTT topics (car status, selections, predictions,
countdowns, feed quality) and publishes pre-built per-floor payloads to
elevator/bank{N}/floor/{F}/display.

Runs alongside predictor.py in the same container via supervisord.
"""

import os
import sys
import json
import time

import paho.mqtt.client as mqtt

# All valid building floors (1-42, skipping 13)
BUILDING_FLOORS = [f for f in range(1, 43) if f != 13]

# Bank assignments
BANK_CARS = {1: [1, 2, 3], 2: [4]}
CAR_BANK = {1: 1, 2: 1, 3: 1, 4: 2}


def load_config():
    """Load configuration from shared volume."""
    config_file = os.getenv('CONFIG_FILE', '/config/settings.json')
    default_config = {
        "mqtt": {"broker": "localhost", "port": 1883, "username": "", "password": ""}
    }
    try:
        if os.path.exists(config_file):
            with open(config_file, 'r') as f:
                config = json.load(f)
                print(f"[signage] Loaded config from {config_file}")
                return config
    except Exception as e:
        print(f"[signage] Error loading config: {e}, using defaults")
    return default_config


# State from subscriptions
car_status = {}       # car_id -> latest status dict
car_selections = {}   # car_id -> [floor, ...]
countdowns = {}       # bank -> countdown array
predictions = {}      # bank -> predictions array
feed_degraded = False


def publish_bank(client, bank: int):
    """Rebuild and publish signage payloads for all floors in a bank."""
    bank_cars = BANK_CARS[bank]

    # Build cars dict (shared across all floors in this bank)
    cars_data = {}
    for car_id in bank_cars:
        s = car_status.get(car_id)
        if not s:
            continue
        cars_data[f"car{car_id}"] = {
            "floor": s.get("floor"),
            "motion": s.get("motion"),
            "direction": s.get("direction"),
            "door": s.get("door"),
            "display_direction": s.get("display_direction"),
            "display_speed": s.get("display_speed"),
            "service_direction": s.get("service_direction"),
            "selections": car_selections.get(car_id, []),
            "is_offline": s.get("is_offline", s.get("motion") == "offline"),
            "is_independent_service": s.get("is_independent_service", False),
            "is_safe_mode": s.get("is_safe_mode", False),
            "is_maintenance": s.get("is_maintenance", False),
            "is_fire_recall": s.get("is_fire_recall", False),
            "is_firefighter": s.get("is_firefighter", False),
        }

    # Index ambient ETAs by (floor, direction) for fast lookup
    countdown_list = countdowns.get(bank, [])
    countdown_index = {}
    for entry in countdown_list:
        countdown_index[(entry["floor"], entry["direction"])] = entry

    # All hall call predictions for this bank (every floor sees all)
    pred_list = predictions.get(bank, [])

    for floor in BUILDING_FLOORS:
        ambient = {}
        for direction in ("up", "down"):
            if floor == 1 and direction == "down":
                continue
            if floor == 42 and direction == "up":
                continue
            entry = countdown_index.get((floor, direction))
            if entry:
                ambient[direction] = {
                    "seconds": entry.get("seconds"),
                    "alert": entry.get("alert"),
                }

        payload = {
            "cars": cars_data,
            "estimated_wait": ambient,
            "predicted_hall_calls": pred_list,
            "feed_degraded": feed_degraded,
        }
        client.publish(
            f"elevator/bank{bank}/floor/{floor}/display",
            json.dumps(payload, separators=(',', ':')),
            retain=True
        )


def on_connect(client, userdata, flags, rc):
    """Subscribe to all input topics on connect."""
    if rc == 0:
        print("[signage] Connected to MQTT broker")
        # Car topics
        for car_id in range(1, 5):
            client.subscribe(f"elevator/car{car_id}/status")
            client.subscribe(f"elevator/car{car_id}/selections")
        # Bank topics
        for bank in (1, 2):
            client.subscribe(f"elevator/bank{bank}/virtual_countdown")
            client.subscribe(f"elevator/bank{bank}/predictions")
        # Feed quality
        client.subscribe("elevator/feed_quality")
        print("[signage] Subscribed to all input topics")
    else:
        print(f"[signage] MQTT connect failed: rc={rc}")


def on_message(client, userdata, msg):
    """Route incoming messages and republish affected bank(s)."""
    global feed_degraded

    topic = msg.topic
    try:
        data = json.loads(msg.payload)
    except (json.JSONDecodeError, ValueError):
        return

    if topic.startswith("elevator/car") and topic.endswith("/status"):
        car_id = int(topic.split("/")[1][3:])
        car_status[car_id] = data
        publish_bank(client, CAR_BANK.get(car_id, 1))

    elif topic.startswith("elevator/car") and topic.endswith("/selections"):
        car_id = int(topic.split("/")[1][3:])
        car_selections[car_id] = data
        publish_bank(client, CAR_BANK.get(car_id, 1))

    elif topic.startswith("elevator/bank") and "virtual_countdown" in topic:
        bank = int(topic.split("/")[1][4:])
        countdowns[bank] = data
        publish_bank(client, bank)

    elif topic.startswith("elevator/bank") and "predictions" in topic:
        bank = int(topic.split("/")[1][4:])
        predictions[bank] = data
        publish_bank(client, bank)

    elif topic == "elevator/feed_quality":
        feed_degraded = data.get("degraded", False)
        publish_bank(client, 1)
        publish_bank(client, 2)


def main():
    config = load_config()
    mqtt_config = config.get("mqtt", {})

    client = mqtt.Client(client_id="signage-feed", clean_session=True)
    client.on_connect = on_connect
    client.on_message = on_message

    username = mqtt_config.get("username", "")
    password = mqtt_config.get("password", "")
    if username:
        client.username_pw_set(username, password)

    broker = mqtt_config.get("broker", "localhost")
    port = mqtt_config.get("port", 1883)

    print(f"[signage] Connecting to MQTT broker at {broker}:{port}")
    client.connect(broker, port, keepalive=60)
    client.loop_forever()


if __name__ == "__main__":
    main()
