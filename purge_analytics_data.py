#!/usr/bin/env python3
"""
Purge Analytics Data
====================
Deletes all data from the InfluxDB bucket to start fresh with fixed logging.

Usage:
    python purge_analytics_data.py [--delete-bucket]

Options:
    --delete-bucket    Delete and recreate the entire bucket (recommended)
    (default)          Delete measurements individually (safer, keeps bucket structure)
"""

import os
import sys
import json
import argparse
from influxdb_client import InfluxDBClient
from influxdb_client.rest import ApiException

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
                print(f"✓ Loaded configuration from {config_file}")
                return config
        else:
            print(f"⚠ Config file not found: {config_file}, using defaults")
            return default_config
    except Exception as e:
        print(f"⚠ Error loading config: {e}, using defaults")
        return default_config

def delete_measurements(client, bucket, org):
    """Delete specific measurements from the bucket"""
    measurements = [
        'floor_stop',
        'trip_pair',
        'floor_change',
        'state_duration',
        'elevator_status',
        'motion_change',
        'door_change',
        'door_cycle',
        'trip',
        'elevator_offline'
    ]

    delete_api = client.delete_api()

    print(f"\n🗑️  Deleting measurements from bucket '{bucket}'...")

    for measurement in measurements:
        try:
            # Delete all data for this measurement from beginning of time to now
            delete_api.delete(
                start="1970-01-01T00:00:00Z",
                stop="2100-01-01T00:00:00Z",
                predicate=f'_measurement="{measurement}"',
                bucket=bucket,
                org=org
            )
            print(f"  ✓ Deleted measurement: {measurement}")
        except ApiException as e:
            if e.status == 404:
                print(f"  - Measurement not found: {measurement}")
            else:
                print(f"  ✗ Error deleting {measurement}: {e}")
        except Exception as e:
            print(f"  ✗ Error deleting {measurement}: {e}")

    print(f"\n✓ Finished deleting measurements")

def delete_and_recreate_bucket(client, bucket_name, org):
    """Delete and recreate the entire bucket"""
    buckets_api = client.buckets_api()

    print(f"\n🗑️  Looking for bucket '{bucket_name}'...")

    # Find the bucket
    try:
        buckets = buckets_api.find_buckets().buckets
        target_bucket = None

        for bucket in buckets:
            if bucket.name == bucket_name:
                target_bucket = bucket
                break

        if target_bucket:
            print(f"  ✓ Found bucket: {bucket_name} (ID: {target_bucket.id})")

            # Delete the bucket
            print(f"  🗑️  Deleting bucket...")
            buckets_api.delete_bucket(target_bucket)
            print(f"  ✓ Bucket deleted")
        else:
            print(f"  - Bucket not found (will create new one)")

        # Recreate the bucket
        print(f"  ➕ Creating new bucket '{bucket_name}'...")

        # Get org ID
        orgs_api = client.organizations_api()
        orgs = orgs_api.find_organizations()
        org_id = None
        for o in orgs:
            if o.name == org:
                org_id = o.id
                break

        if not org_id:
            print(f"  ✗ Organization '{org}' not found")
            return False

        # Create bucket with infinite retention (0 = infinite)
        new_bucket = buckets_api.create_bucket(
            bucket_name=bucket_name,
            org_id=org_id,
            retention_rules=[]  # Empty list = infinite retention
        )

        print(f"  ✓ Created bucket: {bucket_name} (ID: {new_bucket.id})")
        print(f"\n✅ Bucket successfully recreated with clean state")
        return True

    except ApiException as e:
        print(f"  ✗ API Error: {e}")
        return False
    except Exception as e:
        print(f"  ✗ Error: {e}")
        return False

def main():
    parser = argparse.ArgumentParser(
        description='Purge elevator analytics data from InfluxDB'
    )
    parser.add_argument(
        '--delete-bucket',
        action='store_true',
        help='Delete and recreate the entire bucket (recommended for clean start)'
    )

    args = parser.parse_args()

    print("=" * 60)
    print("🧹 Elevator Analytics Data Purge")
    print("=" * 60)

    # Load configuration
    config = load_config()

    url = normalize_url(config.get("influxdb", {}).get("url", "http://influxdb:8086"))
    token = config.get("influxdb", {}).get("token", "my-super-secret-auth-token")
    org = config.get("influxdb", {}).get("org", "elevator")
    bucket = config.get("influxdb", {}).get("bucket", "elevator_data")

    print(f"InfluxDB URL: {url}")
    print(f"Organization: {org}")
    print(f"Bucket: {bucket}")

    if args.delete_bucket:
        print(f"\nMode: Delete and recreate bucket")
        print("⚠️  WARNING: This will delete ALL data in the bucket!")
    else:
        print(f"\nMode: Delete measurements individually")
        print("⚠️  WARNING: This will delete all measurement data!")

    # Confirm action
    response = input("\nAre you sure you want to continue? (yes/no): ")
    if response.lower() != 'yes':
        print("\n❌ Aborted by user")
        sys.exit(0)

    # Connect to InfluxDB
    try:
        print(f"\n🔌 Connecting to InfluxDB...")
        client = InfluxDBClient(url=url, token=token, org=org)

        # Test connection
        health = client.health()
        if health.status == "pass":
            print(f"  ✓ Connected successfully")
        else:
            print(f"  ✗ InfluxDB health check failed: {health.message}")
            sys.exit(1)

        # Perform the purge
        if args.delete_bucket:
            success = delete_and_recreate_bucket(client, bucket, org)
        else:
            delete_measurements(client, bucket, org)
            success = True

        client.close()

        if success:
            print("\n" + "=" * 60)
            print("✅ Data purge completed successfully!")
            print("=" * 60)
            print("\nNext steps:")
            print("1. Restart the data_logger service to begin collecting clean data")
            print("2. Wait a few minutes for new data to accumulate")
            print("3. Check the Analytics dashboard to verify floor 10 is no longer over-represented")
            print("\nTo restart data logger:")
            print("  docker-compose restart data_logger")
        else:
            print("\n❌ Data purge encountered errors")
            sys.exit(1)

    except Exception as e:
        print(f"\n✗ Failed to connect to InfluxDB: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
