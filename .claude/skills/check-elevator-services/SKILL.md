---
name: check-elevator-services
description: Use after restarting any TKE elevator-decoder docker service (elevator-sniffer, elevator-predictor, elevator-datalogger, elevator-analytics, elevator-web, elevator-influxdb, elevator-settings-dev) — verify it didn't enter a crash loop by checking RestartCount, scanning recent logs for tracebacks or exceptions, and watching for die/restart events. Triggers on docker compose restart, supervisor restart, or general "is the sniffer healthy" diagnostics.
---

# Check elevator services for crash loops

A service can appear `Up` while repeatedly crashing and restarting. After any restart, verify health before assuming success.

## Quick check (recommended)

Run the bundled script — loops every elevator-* container, prints status, restart count, health, and the last 3 error log lines per service:

```bash
./bin/check-elevator-services.sh
```

## Manual checks if you need finer detail

```bash
# Restart count for a specific service (should be 0 or low)
docker inspect elevator-predictor --format '{{.Name}}: {{.RestartCount}} restarts'

# All services at once
for c in elevator-predictor elevator-sniffer elevator-datalogger elevator-analytics; do
  echo "$c: $(docker inspect $c --format '{{.RestartCount}}') restarts"
done

# Recent errors in a service log
docker logs elevator-predictor 2>&1 | grep -E "Error|Exception|Traceback" | tail -5

# Watch for crash/restart events live (Ctrl+C to stop)
docker events --filter event=die --filter event=restart
```

## What to do if RestartCount keeps climbing

1. Check logs for the root cause: `docker logs <service> --tail 50`
2. Don't restart again until the cause is fixed — that just re-triggers the crash loop
3. Common culprits: scapy stuck after network event (sniffer), MQTT broker unreachable, InfluxDB out of disk, code error in a file mounted by dev compose
