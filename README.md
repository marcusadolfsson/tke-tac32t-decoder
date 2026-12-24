# TKE Elevator Decoder

Real-time monitoring for ThyssenKrupp (TK Elevator) TAC32T elevator groups, with dispatch prediction. It passively reads elevator status packets off a mirrored switch port, decodes car and hall-call state, predicts which car will answer a hall call, and shows everything on a live web dashboard.

> [!WARNING]
> **Tested on exactly one building.** The protocol was reverse-engineered on a
> single TAC32T installation with 4 cars in 2 banks, one reception display PC, and
> one firmware revision. **We have no knowledge of any other elevator
> configuration**, and no way of knowing how differences would change the packet
> stream. Those differences include car and bank counts, floor count and numbering,
> skipped floors, firmware and controller versions, network layout and addressing,
> and optional features like destination dispatch, fire service or card access
> (fire recall decoding comes from very few events at this one site).
> Expect byte offsets, packet types, car ID encoding, floor mapping, parking
> behaviour and timing constants to be wrong for your site until you verify them
> against your own captures. The predictor's timing defaults and parking zones
> were tuned to the test building only.

> [!CAUTION]
> **Passive, receive-only. Use a port mirror of the reception computer only.**
> The only supported way to connect this software is to a **switch port mirror
> (SPAN / monitor session) of the port the elevator reception or lobby display
> computer is plugged into**. The capture NIC receives a *copy* of that
> computer's traffic and nothing else. See [Network connection](#network-connection-passive-port-mirror-only).

## Network connection: passive port mirror only

```
  Elevator group controllers / cars
               │   (elevator LAN)
        ┌──────┴───────┐
        │    switch    │── port X ──  Reception display PC  (TKE software)
        └──────┬───────┘
               │ mirror (SPAN) of port X  → copy of traffic, one direction only
               ▼
        Capture NIC on the host running this project
        (no IP address, never transmits onto the elevator LAN)
```

Rules this project was built around, and that you should follow too:

- **Mirror only the reception computer's port.** Do not plug into the elevator
  LAN as a normal participant, and do not mirror or tap controller or car ports.
  The reception PC already receives every status packet the decoder needs.
- **The capture interface must not transmit.** Give it no IP address, no DHCP and
  no default route. Where the switch supports it, make the mirror destination
  port ingress-disabled so frames sent from the capture host are dropped.
  Keep the host's management traffic on a separate NIC.
- **This software never sends packets to the elevator network.** It does no
  registration, heartbeats, ACKs, replay, spoofing or commands. The protocol
  notes cover the reception PC's handshake only so the decoder can interpret
  what it sees. Adding any transmit capability is out of scope and will not be
  accepted.
- **Get permission first.** Only do this on equipment you are authorised to
  access, with the building owner's approval and in coordination with your
  elevator service provider. Elevators are life-safety systems.
- **Informational only.** The output is for dashboards and signage. Never use it
  for safety, access control, emergency or life-safety decisions. Displayed state
  and ETAs can be late or wrong.

This project is not affiliated with, endorsed by, or supported by TK Elevator
(thyssenkrupp). "ThyssenKrupp", "TK Elevator" and "TAC32T" are used only to
describe compatibility.

## Features

- Real-time passive packet capture and protocol decoding (UDP; developed against a 4-car, 2-bank site)
- Floor position, motion state, door status, direction tracking
- Hall call and floor selection detection
- Car mode detection: fire recall, safe mode, independent service, maintenance
- Dispatch prediction with ETA-first scoring
- Quick Access ambient ETAs for floors 1-7
- Feed quality monitoring (detects degraded packet capture)
- Modern web dashboard with live status and analytics
- InfluxDB time-series storage with per-car timing analytics
- Docker deployment with hot-reload dev mode

## Quick Start

```bash
# Initialize config volume
./config.sh init

# Edit configuration (set the port-mirror capture interface, MQTT broker)
./config.sh edit

# Export to .env for docker-compose
./config.sh export

# Start all services
docker compose up -d

# View dashboard
open http://localhost:4000
```

## Architecture

```
  Port mirror of reception PC (UDP 6010/7038/7039, receive-only)
           │
           ▼
  ┌─────────────────┐     ┌──────────────┐
  │ elevator-sniffer │────▶│ MQTT Broker  │
  │ (decoder.py)     │     └──────┬───────┘
  └─────────────────┘        │    │    │
                             │    │    │
              ┌──────────────┘    │    └──────────────┐
              ▼                   ▼                   ▼
  ┌──────────────────┐ ┌─────────────────┐ ┌─────────────────┐
  │ elevator-web     │ │ elevator-       │ │ elevator-       │
  │ React Dashboard  │ │ datalogger      │ │ predictor       │
  │ :4000            │ │ → InfluxDB      │ │ ETA + dispatch  │
  └──────────────────┘ └────────┬────────┘ └─────────────────┘
                                ▼
                    ┌──────────────────┐
                    │ elevator-        │
                    │ analytics (API)  │
                    │ ← InfluxDB :4002 │
                    └──────────────────┘
```

### Services

| Container | File | Purpose |
|-----------|------|---------|
| `elevator-sniffer` | `elevator_sniffer.py` + `decoder.py` | Captures packets, decodes protocol, publishes to MQTT |
| `elevator-datalogger` | `data_logger.py` | MQTT subscriber, writes to InfluxDB |
| `elevator-predictor` | `prediction/predictor.py` | Dispatch prediction (ETA-first) and Quick Access ETAs |
| `elevator-analytics` | `analytics_api.py` | Flask REST API for stats and per-car timing |
| `elevator-web` | `web/` | React dashboard + settings service |
| `elevator-influxdb` | — | Time-series database |

### Ports

| Port | Service |
|------|---------|
| 4000 | Web Dashboard |
| 4002 | InfluxDB |

### Web UI Routes

| Route | Purpose |
|-------|---------|
| `/` | Dashboard — live elevator status |
| `/analytics` | Analytics — predictions, timing, history |
| `/settings` | Settings — MQTT, InfluxDB config |

## Configuration

Configuration is stored in Docker volume `elevator-config`:

```bash
./config.sh init      # Initialize config volume
./config.sh edit      # Edit settings.json
./config.sh export    # Export to .env
./config.sh view      # View current config
./config.sh backup    # Create backup
```

### Key Settings

Edit `settings.json`:

```json
{
  "mqtt": {
    "broker": "localhost",
    "port": 1883,
    "websocket_port": 9001,
    "username": "",
    "password": ""
  },
  "network": {
    "interface": "eth0"
  }
}
```

`network.interface` must be the NIC that receives the **port mirror of the reception computer** (see [Network connection](#network-connection-passive-port-mirror-only)). Find it with `ip link show`.

## MQTT Topics

### Car Status: `elevator/car{1-4}/status`

Published by sniffer on state change. Retained.

```json
{
  "floor": 15,
  "motion": "moving",
  "direction": "up",
  "door": "closed",
  "travel_direction": "up",
  "service_direction": "down",
  "display_direction": "up",
  "is_parking": false,
  "is_offline": false,
  "is_independent_service": false,
  "is_secure": true,
  "is_safe_mode": false,
  "is_maintenance": false,
  "is_watchdog": false,
  "is_fire_recall": false,
  "is_firefighter": false
}
```

Car modes come mostly from packet type 0x1f, byte[8]:

| Value | Mode | Field |
|-------|------|-------|
| `0x21` | Normal service ("Security" in the TKE app) | `is_secure` |
| `0x13` | Fire recall: car sent to the lobby, doors held open | `is_fire_recall` |
| `0x12` | Firefighter control from inside the car (inferred from one event) | `is_firefighter` |
| `0x01` | Safe mode ("Safeties" or "SAFE" in the TKE app) | `is_safe_mode` |
| `0x15` | Independent service (decoded from type 0x1e) | `is_independent_service` |

`is_maintenance` is the catch-all for a car that is not in normal service, and stays `true` during fire recall and firefighter control. This status is for display only. Never use it as a fire alarm or life-safety signal.

### Floor Selections: `elevator/car{1-4}/selections`

Active floor selections (includes pending). Array of floor numbers.

### Hall Calls: `elevator/bank{1,2}/halls/{up,down}`

Active hall calls for a bank/direction. Array of floor numbers.

### Predictions: `elevator/bank{1,2}/predictions`

Active dispatch predictions with ETA, confidence, predicted car.

### Quick Access ETAs: `elevator/bank{1,2}/virtual_countdown`

Ambient + real ETAs for floors 1-7, published every 1s.

### Feed Quality: `elevator/feed_quality`

Published every 30s. Tracks floor skips per car to detect degraded packet capture.

See `CLAUDE.md` for full MQTT topic documentation with message formats.

## Protocol

ThyssenKrupp TAC32T elevator control protocol over UDP (ports 6010, 7038, 7039), **as observed at a single site**. Your installation may differ.

| Packet Type | Purpose | Key Location |
|-------------|---------|-------------|
| 0x22 | Car status (floor, motion, direction) | byte[8] motion, byte[9] direction, byte[12] floor |
| 0x20 | Door state (authoritative) | byte[8] door lifecycle, byte[10] at-floor |
| 0x1f | Car mode (normal, safe mode, fire recall) | byte[8] |
| 0x1e | Independent service | byte[8] bit 3 |
| 0x02 | Floor selections | bytes[8:N] bitmask |
| 0x06 | Hall calls UP | bytes[8:N] bitmask |
| 0x08 | Hall calls DOWN | bytes[8:N] bitmask |
| 0x7c | Floor lock / badge scan | bytes[8:14] bitmask |
| 0x38 | Building configuration | Firmware, building name, city |
| 0x3e | Device identity | Per-car serial / job numbers |

See `decoder-dev/CLAUDE.md` for full protocol documentation.

## Development Mode

Hot reload for web UI and volume mounts for Python:

```bash
# Start dev mode
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d

# Web UI changes hot reload automatically
# Python changes require restart (always use full -f flags):
docker compose -f docker-compose.yml -f docker-compose.dev.yml restart sniffer
docker compose -f docker-compose.yml -f docker-compose.dev.yml restart predictor

# Switch back to production
docker compose -f docker-compose.yml -f docker-compose.dev.yml down
docker compose up -d --build
```

## Troubleshooting

### No packets captured
```bash
# Check interface
ip link show

# Verify the mirror is delivering traffic (read-only capture)
sudo tcpdump -i eth0 -n -c 20 udp

# Update NETWORK_INTERFACE in config
./config.sh edit
```

### Container issues
```bash
# Check logs
docker compose logs -f sniffer
docker compose logs -f predictor

# Check for crash loops (restart count should be 0)
for c in elevator-predictor elevator-sniffer elevator-datalogger elevator-analytics; do
  echo "$c: $(docker inspect $c --format '{{.RestartCount}}') restarts"
done
```

### Packets arrive but decoding looks wrong

This is expected on any site other than the one it was built on. Start with
`decoder-dev/live_decoder.py` and the protocol notes in `decoder-dev/CLAUDE.md`
and check car ID bytes, floor mapping (the test site skips floor 13) and packet
types against your own captures. Never publish raw captures without scrubbing
them: some packets carry the building name, city and device serial numbers.

## License

MIT License. See [LICENSE](LICENSE). Provided as-is, with no warranty.
