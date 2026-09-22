# TKE Elevator Decoder

ThyssenKrupp TAC32T elevator protocol decoder with real-time monitoring dashboard.

**Constraints:** passive and receive-only. The capture NIC is fed by a switch port mirror of the reception computer's port; never add code that transmits on the elevator network. Protocol knowledge comes from a single installation, so don't assume it generalises.

## Quick Reference

### Docker Commands

```bash
# Production
docker compose up -d
docker compose down

# Development (hot reload)
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
docker compose -f docker-compose.yml -f docker-compose.dev.yml down
```

### Ports

| Port | Service |
|------|---------|
| 4000 | Web UI |
| 4002 | InfluxDB |

### Web UI Routes

| Route | Purpose |
|-------|---------|
| `/` | Dashboard - live elevator status |
| `/analytics` | Analytics - predictions, timing, history |
| `/settings` | Settings - MQTT, InfluxDB config |

## Architecture

### Services

| Container | File | Purpose |
|-----------|------|---------|
| `elevator-sniffer` | `elevator_sniffer.py` | Sniffs packets, decodes protocol, publishes to MQTT |
| `elevator-datalogger` | `data_logger.py` | MQTT subscriber, writes to InfluxDB |
| `elevator-analytics` | `analytics_api.py` | Flask REST API for stats and per-car timing |
| `elevator-predictor` | `prediction/predictor.py` | Dispatch prediction (ETA-first) |
| `elevator-web` | `web/` | React dashboard + settings service |
| `elevator-influxdb` | - | Time-series database |

See `decoder-dev/CLAUDE.md` for TAC32T protocol documentation.
See `prediction/CLAUDE.md` for dispatch predictor internals (ETA calculation, scoring, debugging).

## Development Mode

**IMPORTANT: Always use dev mode when making code changes.** Dev mode provides hot reload for web UI and volume mounts for Python services, so changes take effect without rebuilding images.

### Start Dev Environment

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

### What's Different in Dev Mode

| Service | Production | Development |
|---------|------------|-------------|
| Web UI | Built static files via nginx | `npm start` with hot reload (`elevator-web-dev`) |
| Python services | Files copied into image | Files mounted as volumes (edit + restart) |
| Settings | Inside web container | Separate `settings-dev` container |

To verify dev mode is active: `docker inspect elevator-analytics --format '{{range .Mounts}}{{.Type}}: {{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'` should show bind mounts for the Python files; `docker ps | grep elevator` should show `elevator-web-dev` (not `elevator-web`).

### Editing Code

| File | After editing... |
|------|------------------|
| `web/src/*` | Auto hot reload (instant) |
| `elevator_sniffer.py` | `docker compose -f docker-compose.yml -f docker-compose.dev.yml restart sniffer` |
| `data_logger.py` | `docker compose -f docker-compose.yml -f docker-compose.dev.yml restart datalogger` |
| `analytics_api.py` | `docker compose -f docker-compose.yml -f docker-compose.dev.yml restart analytics` |
| `prediction/*.py` | `docker compose -f docker-compose.yml -f docker-compose.dev.yml restart predictor` |

**Always use the full `-f docker-compose.yml -f docker-compose.dev.yml` flags** when restarting services to ensure volume mounts are preserved. After any restart, verify the service didn't enter a crash loop — see the `check-elevator-services` skill or run `./bin/check-elevator-services.sh`.

### Switch Back to Production

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml down
docker compose up -d --build
```

## Production Mode

```bash
docker compose up -d
```

Uses pre-built images. To rebuild after code changes: `docker compose up -d --build`.

## Configuration

Config stored in Docker volume `elevator-config`. Manage with:

```bash
./config.sh init    # Initialize config volume
./config.sh edit    # Edit settings.json
./config.sh export  # Export to .env
```

## Key Files

```
elevator_sniffer.py          # Packet capture and MQTT publishing
decoder.py                   # TAC32T protocol decoder
data_logger.py               # MQTT to InfluxDB logger
analytics_api.py             # REST API for analytics and per-car timing
prediction/
  predictor.py               # Dispatch predictor (ETA-first primary method)
  predictor_defaults.json    # Static timing/scoring defaults
  signage_feed.py            # MQTT aggregator for per-floor signage displays (update when topic schemas change)
web/
  src/App.js                 # Main React component (live elevator status)
  src/Analytics.js           # Analytics dashboard (predictions, timing, method comparison)
  src/Analytics.css          # Analytics styles
  src/Settings.js            # Settings page
  settings_service.py        # Flask settings API
bin/
  check-elevator-services.sh        # Crash-loop check after restart
  clear-prediction-data.sh          # Reset predictor stats + InfluxDB measurements
  rotate-virtual-countdown-debug.sh # Backup + truncate predictor debug snapshots
  purge-predictor-logs.sh           # Tail-trim append-only JSONL logs to bound disk (daily cron)
```

## Log retention

The predictor's append-only JSONL logs (`dispatch_decisions.jsonl`,
`virtual_countdown_debug_bank{1,2}.jsonl`, `training_data.jsonl` in the
`predictor-data` volume) grow unbounded — left alone they reached 17 GB and
filled a 62 GB disk to 93%. `bin/purge-predictor-logs.sh` tail-trims each to a
line cap (deterministic size bound, ~3.4 GB total) and runs daily at 04:17 via
`/etc/cron.d/predictor-purge` (root; logs to `/var/log/predictor-purge.log`).
Safe to run by hand any time. The writers use `open(path, 'a')` per line so the
atomic trim doesn't disturb them. Adjust `KEEP_*` constants at the top of the
script to change retention.

## On-demand skills

These auto-load when their topic comes up — you don't need to invoke them by hand. See `.claude/skills/<name>/SKILL.md` for full content.

- **`mqtt-topics`** — MQTT topic schemas published by the decoder (car status, hall calls, predictions, virtual_countdown, signage feed, feed quality, alerts).
- **`check-elevator-services`** — Verify a docker service didn't enter a crash loop after restart.
- **`clear-prediction-data`** — Reset dispatch prediction stats (predictor files + InfluxDB measurements).
- **`debug-virtual-countdown`** — Diagnose jumpy/wrong Quick Access ETAs and the predictor's debug snapshot files.
