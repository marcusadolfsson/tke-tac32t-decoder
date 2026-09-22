#!/usr/bin/env python3
"""
Settings Service - Manages runtime configuration for all elevator monitoring services
"""
import os
import json
import logging
from flask import Flask, jsonify, request
from flask_cors import CORS
import docker

app = Flask(__name__)
CORS(app)  # Allow web UI to access API

# Docker client (for restarting containers)
docker_client = None
try:
    docker_client = docker.from_env()
    logger = logging.getLogger(__name__)
    logger.info("Docker client initialized successfully")
except Exception as e:
    logger = logging.getLogger(__name__)
    logger.warning(f"Could not initialize Docker client: {e}. Auto-restart will be disabled.")

# Configuration
CONFIG_FILE = os.getenv('CONFIG_FILE', '/config/settings.json')
DEFAULT_CONFIG = {
    "mqtt": {
        "broker": "mqtt.example.com",
        "port": 1883,
        "username": "",
        "password": "",
        "websocket_port": 443
    },
    "network": {
        "interface": "eth0"
    },
    "influxdb": {
        "url": "elevators-influxdb.example.com",
        "token": "my-super-secret-auth-token",
        "org": "elevator",
        "bucket": "elevator_data",
        "username": "admin",
        "password": "adminpassword"
    },
    "services": {
        "web_port": 4000,
        "analytics_port": 4001,
        "influxdb_port": 4002,
        "settings_port": 4003
    }
}

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def load_settings():
    """Load settings from file, create with defaults if not exists"""
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as f:
                settings = json.load(f)
                logger.info(f"Loaded settings from {CONFIG_FILE}")
                # Merge with defaults to handle new fields
                return merge_with_defaults(settings, DEFAULT_CONFIG)
        else:
            logger.info(f"Config file not found, creating with defaults: {CONFIG_FILE}")
            save_settings(DEFAULT_CONFIG)
            return DEFAULT_CONFIG.copy()
    except Exception as e:
        logger.error(f"Error loading settings: {e}")
        return DEFAULT_CONFIG.copy()


def merge_with_defaults(settings, defaults):
    """Recursively merge settings with defaults to handle missing fields"""
    result = defaults.copy()
    for key, value in settings.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = merge_with_defaults(value, result[key])
        else:
            result[key] = value
    return result


def save_settings(settings):
    """Save settings to file"""
    try:
        os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
        with open(CONFIG_FILE, 'w') as f:
            json.dump(settings, f, indent=2)
        logger.info(f"Saved settings to {CONFIG_FILE}")
        return True
    except Exception as e:
        logger.error(f"Error saving settings: {e}")
        return False


def restart_services():
    """Restart Docker containers to apply new settings"""
    if not docker_client:
        logger.warning("Docker client not available, cannot restart services")
        return False, "Docker API not available"

    try:
        # List of containers to restart (exclude web container to avoid killing ourselves)
        containers_to_restart = [
            'elevator-sniffer',
            'elevator-datalogger',
            'elevator-analytics'
        ]

        restarted = []
        for container_name in containers_to_restart:
            try:
                container = docker_client.containers.get(container_name)
                container.restart()
                restarted.append(container_name)
                logger.info(f"Restarted container: {container_name}")
            except docker.errors.NotFound:
                logger.warning(f"Container not found: {container_name}")
            except Exception as e:
                logger.error(f"Error restarting {container_name}: {e}")

        if restarted:
            return True, f"Restarted services: {', '.join(restarted)}"
        else:
            return False, "No services were restarted"

    except Exception as e:
        logger.error(f"Error restarting services: {e}")
        return False, str(e)


@app.route('/api/health', methods=['GET'])
def health():
    """Health check endpoint"""
    return jsonify({"status": "healthy", "service": "settings"}), 200


@app.route('/api/settings', methods=['GET'])
def get_settings():
    """Get current settings"""
    try:
        settings = load_settings()
        # Don't return sensitive data like passwords in full
        safe_settings = settings.copy()
        if safe_settings.get('mqtt', {}).get('password'):
            safe_settings['mqtt']['password'] = '***REDACTED***'
        if safe_settings.get('influxdb', {}).get('password'):
            safe_settings['influxdb']['password'] = '***REDACTED***'
        if safe_settings.get('influxdb', {}).get('token'):
            safe_settings['influxdb']['token'] = '***REDACTED***'
        return jsonify(safe_settings), 200
    except Exception as e:
        logger.error(f"Error getting settings: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/settings', methods=['POST', 'PUT'])
def update_settings():
    """Update settings"""
    try:
        new_settings = request.json
        if not new_settings:
            return jsonify({"error": "No settings provided"}), 400

        # Load current settings
        current_settings = load_settings()

        # Update with new settings
        updated_settings = merge_with_defaults(new_settings, current_settings)

        # Save
        if save_settings(updated_settings):
            logger.info("Settings updated successfully")

            # Automatically restart services to apply new settings
            restart_success, restart_message = restart_services()

            if restart_success:
                return jsonify({
                    "status": "success",
                    "message": f"Settings saved and services restarted! {restart_message}"
                }), 200
            else:
                return jsonify({
                    "status": "partial_success",
                    "message": f"Settings saved, but auto-restart failed: {restart_message}. Please restart manually: docker-compose restart"
                }), 200
        else:
            return jsonify({"error": "Failed to save settings"}), 500

    except Exception as e:
        logger.error(f"Error updating settings: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/settings/reload', methods=['POST'])
def reload_settings():
    """Trigger settings reload (for future use - services can poll this)"""
    try:
        settings = load_settings()
        return jsonify({
            "status": "success",
            "message": "Settings reloaded. Services need to be restarted to apply changes."
        }), 200
    except Exception as e:
        logger.error(f"Error reloading settings: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/settings/reset', methods=['POST'])
def reset_settings():
    """Reset settings to defaults"""
    try:
        if save_settings(DEFAULT_CONFIG):
            logger.info("Settings reset to defaults")
            return jsonify({
                "status": "success",
                "message": "Settings reset to defaults"
            }), 200
        else:
            return jsonify({"error": "Failed to reset settings"}), 500
    except Exception as e:
        logger.error(f"Error resetting settings: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/predictions/clear', methods=['POST'])
def clear_predictions():
    """Clear all prediction data and restart services"""
    if not docker_client:
        return jsonify({"error": "Docker API not available"}), 500

    errors = []
    successes = []

    try:
        # 1. Clear predictor local files
        try:
            predictor = docker_client.containers.get('elevator-predictor')
            result = predictor.exec_run(
                'rm -f /data/predictor/dispatch_decisions.jsonl '
                '/data/predictor/learned_params.json '
                '/data/predictor/training_data.jsonl'
            )
            if result.exit_code == 0:
                successes.append("Cleared predictor files")
            else:
                errors.append(f"Failed to clear predictor files: {result.output.decode()}")
        except Exception as e:
            errors.append(f"Predictor file cleanup error: {e}")

        # 2. Clear InfluxDB prediction measurements
        measurements = [
            'dispatch_outcomes', 'dispatch_predictions', 'method_outcomes',
            'prediction_accuracy', 'prediction_method_accuracy',
            'prediction_window_accuracy', 'prediction', 'prediction_outcome'
        ]
        try:
            influx = docker_client.containers.get('elevator-influxdb')
            for measurement in measurements:
                result = influx.exec_run(
                    f'influx delete --bucket elevator_data --org elevator '
                    f'--start "1970-01-01T00:00:00Z" --stop "2030-01-01T00:00:00Z" '
                    f'--predicate "_measurement=\\"{measurement}\\""'
                )
                if result.exit_code != 0:
                    errors.append(f"Failed to clear {measurement}")
            successes.append(f"Cleared {len(measurements)} InfluxDB measurements")
        except Exception as e:
            errors.append(f"InfluxDB cleanup error: {e}")

        # 3. Restart predictor and analytics
        containers_to_restart = ['elevator-predictor', 'elevator-analytics']
        restarted = []
        for container_name in containers_to_restart:
            try:
                container = docker_client.containers.get(container_name)
                container.restart()
                restarted.append(container_name)
            except Exception as e:
                errors.append(f"Failed to restart {container_name}: {e}")

        if restarted:
            successes.append(f"Restarted: {', '.join(restarted)}")

        # Return result
        if errors:
            return jsonify({
                "status": "partial_success" if successes else "error",
                "message": "; ".join(successes + errors)
            }), 200 if successes else 500
        else:
            return jsonify({
                "status": "success",
                "message": "; ".join(successes)
            }), 200

    except Exception as e:
        logger.error(f"Error clearing predictions: {e}")
        return jsonify({"error": str(e)}), 500


if __name__ == '__main__':
    # Initialize config file if it doesn't exist
    load_settings()

    # Start Flask server
    port = int(os.getenv('PORT', 4003))
    app.run(host='0.0.0.0', port=port, debug=False)
