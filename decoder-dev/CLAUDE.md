# ThyssenKrupp TAC32T Elevator Protocol

UDP protocol documentation for the TAC32T elevator system, reverse-engineered from network traffic.

> **Scope and limits.** Everything below was observed on **one installation
> only** (4 cars in 2 banks, one reception display PC) by passively reading a
> **port mirror of the reception computer's switch port**. We have no knowledge
> of other TAC32T sites, firmware revisions, car/bank counts, floor numbering
> schemes, or network layouts, or of how any of those would change the packet
> stream. Byte offsets, packet lengths, car IDs, IP addresses, floor ranges and
> timing constants may all differ elsewhere. Treat this as a field notebook, not a
> specification. Not affiliated with or endorsed by TK Elevator.

## Table of Contents

1. [Quick Reference](#quick-reference)
2. [System Overview](#system-overview)
3. [Packet Formats](#packet-formats)
4. [Decoded Packet Types](#decoded-packet-types)
5. [Appendix](#appendix)

---

## Quick Reference

### What's Fully Decoded

| Data | Packet | Location | Encoding |
|------|--------|----------|----------|
| **Current Floor** | Type 0x22 | byte[12] | Internal: 1-12 direct, 13+ add 1 for building floor |
| **Floor Display** | Type 0x22 | bytes[20:22] | ASCII e.g. "20", "37" |
| **Motion State** | Type 0x22 | byte[8] | Arrival: moving→slowing→leveling→aligning→stopped. Departure: stopped→door_locked→moving. |
| **Direction** | Type 0x22 | byte[8] | Physical movement: odd=up, even=down, 0x00=none. Null when stopped. |
| **Travel Direction** | Type 0x22 | byte[9] upper | Car's committed direction. Persists while stopped. Used by predictor to determine path. |
| **Service Direction** | Type 0x22 | byte[9] bits 0-1 | Which hall call direction car will serve. Changes 3-4 floors early. Used for stop_reason inference. |
| **Parking** | Type 0x22 | bytes[8:9] | door_locked + no service direction = repositioning (no call being served) |
| **Door State** | Type 0x20 | byte[8] | Authoritative source. Lifecycle: closed(0x9a)→opening(0x11)→open(0x01/0x21/0x60)→closing(0x62/0x02)→closed(0x12/0x98). |
| **At-Floor** | Type 0x20 | byte[10] | 0x1a=at floor (aligned), 0x9a=in transit. Distinguishes stopped-at-floor vs passing-through. |
| **Floor Selections** | Type 0x02 | bytes[8:N] | Bitmask (see Type 0x02) |
| **Hall Calls UP** | Type 0x06 | bytes[8:N] | Bitmask, N = byte[6] (0x02, 0x04, or 0x06) |
| **Hall Calls DOWN** | Type 0x08 | bytes[8:N] | Same encoding as UP calls |
| **Badge Scan** | Type 0x7c | bytes[8:14] | >5 floors unlocked = badge scan |
| **Building Config** | Type 0x38 | 130-136 bytes | Firmware version, building name, city |
| **Device Identity** | Type 0x3e | 20-50 bytes | Per-car serial / job numbers (redacted here) |
| **Encoder Position** | Type 0x22 | bytes[14:15] | Absolute tape marker, fixed per (car, floor). ~0.88s between transitions at cruise. |
| **Motion Phase** | Type 0x22 | byte[13] | 4-phase: 0x83=at-floor, 0xc0=in-transit, 0xc2=approaching, 0xc3=transition |
| **Floor Zone** | Type 0x22 | byte[16] | 0x00=low(F1-7), 0x01=mid-low(F11-19), 0x02=mid-high(F28-31), 0x03=high(F40-42) |
| **Independent Service** | Type 0x1e | byte[8] bit 3 (`0x08`) | `0x10`=available, `0x18`=unavailable for group dispatch. Confirmed by physical key-toggle on Car 4: MQTT state updates within ~1 s of turning the key (Type 0x1e fires immediately on state change, separate from its ~8 s steady-state cadence). May also assert in fire service / emergency power / inspection modes — encoding is "not available for dispatch" rather than strictly IS, which is the correct behavior for predictor exclusion. |
| **Safe Mode** | Type 0x1f | byte[8] bit 5 (`0x20`) | Bit 5 cleared = safe mode (controller-shutdown / out of service). Normal operation byte[8] = `0x21` steady-state or `0x33` during transient activity (both with bit 5 set). Safe mode byte[8] = `0x01` (bit 5 cleared); a sub-state `0x03` has also been observed with bit 5 still cleared — same detection result. Observed while a car was in safe mode: bit 5 was set in every normal sample and cleared in every safe-mode sample. Independent of the IS bit — both can be set simultaneously and are reported as separate `is_safe_mode` and `is_independent_service` MQTT fields. ~8 s detection latency (Type 0x1f cadence). |
| **Fire Recall** | Type 0x1f | byte[8] == `0x13` | Seen during live fire recalls: the cars of a bank flip together, run to the lobby and hold their doors open. Release: `0x13` → `0x22` (~1 s) → `0x21`. Match the exact value: `0x15` (IS) also has bit 4 set. Published as `is_fire_recall`; `is_maintenance` stays set too. |
| **Firefighter control** (inferred) | Type 0x1f | byte[8] == `0x12` | One car, one event, while it was driven by cab buttons during a recall; back to `0x13` a few seconds after its doors opened at the lobby. Published as `is_firefighter`. |
| **Fire signal, bank level** (not used) | CONTROLLER 0x27 / 0x28 | data | Controller read `08 00` / `04 00` during a recall, `10 00` / `05 00` normally. Seen in one event. |
| **Service Mode** (diagnostic) | Detected by **packet-type emergence** | Types `0x21`, `0x24`, `0x3d`, `0xb8` | Cars in diagnostic / "HW VID F" service mode emit packet types that normal cars never send: `0x21`, `0x24`, `0x3d`, `0xb8`. While in this mode the car also suppresses normal beacons (Type 0x1f stops entirely; Type 0x1e shifts from len=10 to extended variants ≥ 58 bytes; Type 0x06 from len=10 to len=74). Detection rule: any of those four types from a car latches `is_service_mode = True`; cleared after `SERVICE_MODE_TIMEOUT_SECONDS` (60 s) of silence on those types. We don't yet have a single bit/byte marker for this state because the entire packet population changes — a follow-up could find a bit in another long-running packet that flips. Discovered 2026-05-05 while Car 4 was in this state. |

### Not Yet Decoded

| Data | Notes |
|------|-------|
| **Maintenance** | Stub field `is_maintenance` in MQTT payload. No known packet/byte identified yet. |

### Floor Conversion

```python
def internal_to_floor(internal):
    """Convert internal byte to building floor (13 skipped)."""
    return internal if internal <= 12 else internal + 1

def floor_to_internal(floor):
    """Convert building floor to internal byte."""
    return floor if floor <= 12 else floor - 1
```

### Car ID Mapping

| Byte | Car | Bank | IP Address |
|------|-----|------|------------|
| 0x11 | 1 | 1 | 192.168.0.17 |
| 0x12 | 2 | 1 | 192.168.0.18 |
| 0x13 | 3 | 1 | 192.168.0.19 |
| 0x21 | 4 | 2 | 192.168.0.33 |

---

## System Overview

### Configuration

- **Building (test site)**: 42 floors (floor 13 skipped in numbering)
- **Elevators**: 4 cars in 2 banks
- **Protocol**: UDP on ports 6010, 7038, 7039
- **Network**: 192.168.0.x subnet

### Network Topology

| IP Address | Role |
|------------|------|
| 192.168.0.3 | Reception display computer |
| 192.168.0.5 | RDP client |
| 192.168.0.17 | Car 1 - Bank 1 group controller |
| 192.168.0.18 | Car 2 - Bank 1 |
| 192.168.0.19 | Car 3 - Bank 1 |
| 192.168.0.33 | Car 4 - Bank 2 group controller |
| 192.168.0.251 | Auxiliary device (beacon source) |

### Reception Display Communication (192.168.0.3)

The reception display computer (`.3`) receives car/controller status packets and sends ACKs and heartbeats. Bidirectional traffic is visible because the capture interface receives a **passive switch port mirror (SPAN) of the reception computer's port** — see the top-level README.

#### ACK / opcode encoding

Every record `.3` emits is 8 bytes: `ff 00 04 SS TT XX YY ZZ`

- `SS` = counter byte. For ACKs, echoes byte[7] of the originating packet. For SUBSCRIBE records, always `0x00`.
- `TT` = packet type the record refers to (0x22, 0x20, 0x06, …).
- `XX YY ZZ` = 3-byte trailer that acts as the **opcode**:

| Trailer | Meaning | When seen |
|---------|---------|-----------|
| `00 04 20` | ACK | Steady state, every car packet |
| `00 01 09` | SUBSCRIBE ("I want type TT") | Registration burst at startup |
| `01 04 20` | ACK, subtype 1 | Type 0x71 only |
| `01 01 09` | SUBSCRIBE, subtype 1 | Type 0x71 only, registration |
| `00 02 00` | (unknown) | Seen ~22× post-registration |
| `00 05 20` | (unknown) | Seen rarely |

Multiple records are batched into one UDP datagram (up to 10 records observed). Datagram header is the standard 4-byte prefix:
- `02 XX c8 96` (INTER_CAR) for car-targeted records (`XX` = car ID byte 0x11/0x12/0x13/0x21)
- `02 XX c8 32` (CONTROLLER_CMD) for controller-targeted records (`XX` = 0x11 or 0x21)

#### Heartbeat families (21.0 s cycle)

Three families fire every **21.00 s ± 0.1 s**. Each carries its own monotonic counter `SS`. Counters reset to `0x01` on `.3` startup.

| Family bytes | Records per cycle | Targets | Header |
|---|---|---|---|
| `01 00 02 SS 00 00` | 1 (keepalive) | All 4 cars (unicast) | `02 XX c8 96` |
| `73 01 02 SS 00 00` + `9b 00 02 SS 00 00` | 2 (status sync) | All 4 cars (unicast) | `02 XX c8 96` |
| `07 00 02 SS 00 00` + `05 00 02 SS 00 00` + `9c 00 02 SS-1 00 00` | 3 (config sync) | Controllers `.17`/`.33` only | `02 XX c8 32` |

The `9c 00 02 SS-1` sub-record carries a counter one less than the others — this is `.3` ACKing the **controller's own previous heartbeat to `.3`** (heartbeats are bidirectional; this slot piggybacks the reverse-direction ACK onto the outgoing config-sync).

#### Registration sequence (startup handshake)

When `.3` starts, it broadcasts **6 datagrams to `192.168.0.255:6010` within ~0.3 s**:

| # | Header | Length | Subscribed types | Embedded heartbeats (`SS=01`) |
|---|---|---|---|---|
| 1 | `02 11 c8 96` | 102 | 0x02, 0x1f, 0x20, 0x22, 0x71, 0x7c, 0x80, 0x82, 0xc0, 0xc1 | `01 00 02`, `73 01 02`, `9b 00 02` |
| 2 | `02 12 c8 96` | 102 | same | same |
| 3 | `02 13 c8 96` | 102 | same | same |
| 4 | `02 21 c8 96` | 102 | same | same |
| 5 | `02 10 c8 32` | 86 | 0x06, 0x08, 0x86, 0x8a, 0x93, 0x95, 0x97, 0x99 | `07 00 02`, `05 00 02`, `9c 00 02` |
| 6 | `02 20 c8 32` | 86 | same | same |

Two restart captures produced byte-identical broadcast payloads.

`0x10` and `0x20` are **bank-group addresses** (bank 1 and bank 2 group, respectively). They appear *only* in the registration broadcasts; after registration, controller traffic uses the regular car ID (`0x11` for bank 1, `0x21` for bank 2) with the `c8 32` suffix.

Within ~500 ms after the broadcasts, `.3` unicasts catch-up ACKs (normal `00 04 20` trailer) to each car for any packets sent during the registration window. Then steady state.

#### Reception software settings (observed in `.3`'s configuration UI)

The reception software runs **two server instances** on the same PC, one per bank:

| Field | Group01 | Group02 |
|-------|---------|---------|
| Group Number | 1 | 2 |
| Job Number | *(redacted)* (= Car 1 serial = bank 1 group controller) | *(redacted)* (= Car 4 serial = bank 2 group controller) |
| Foreign Node | 0 | 0 |
| Client/Server | Server | Server |
| (Server) PC Node | 0 | 0 |
| Server Group Number | 255 | 255 |

**Interpretation is uncertain** — the field names are TKE-internal abstractions and may not map directly to wire bytes:

- **`Server Group Number = 255`** literally matches the broadcast destination `192.168.0.255`. Most likely the IP suffix used for registration broadcasts, not a node ID.
- **`Group Number 1/2`** = bank index. Matches `Job Number` (the bank's group controller serial).
- **`PC Node = 0`** is ambiguous. Two readings:
  - (a) The reception PC's own ID on a PC bus (would let multiple PCs coexist with distinct IDs).
  - (b) The ID of the **group controller** this instance subscribes to ("the server I connect to is at node 0"). The "Client/Server: Server" toggle then describes the *role this PC plays*, not the protocol direction.
  - Reading (b) is more consistent with the protocol evidence: registration is byte-identical across restarts, so PC Node is *not* embedded in any registration byte we've identified. If it were a per-instance ID, changing it should change the wire bytes.
- **`Foreign Node = 0`** unclear; possibly the ID of a peer reception PC for inter-PC communication.
- **`Client/Server = Server`** at the application layer: `.3` aggregates car data and re-serves it to other displays (e.g., the RDP client at `.5`). At the wire layer the role is reversed — cars are producers, `.3` is a subscriber.

#### Open questions

1. What do `00 02 00` and `00 05 20` trailers mean? Seen post-registration but rarely.
2. Does changing "PC Node" in the settings change anything on the wire? If not, it's purely internal config and we don't need to model it.

> **Out of scope, permanently:** this project never transmits on the elevator
> network — no registration, heartbeats, ACKs, replay, or commands. The
> registration and heartbeat notes above exist only so the passive decoder can
> interpret what it observes.

#### Reception floor selection commands

The reception display can send floor selections to specific cars (1–4). This functions like an in-cabin button press but initiated remotely. The command packet format is **not decoded** and is deliberately not documented here: this project only observes elevator state and never issues commands.

---

## Packet Formats

Four main elevator packet formats, identified by header bytes:

| Format | Header | Direction | Purpose |
|--------|--------|-----------|---------|
| **CAR_STATUS** | `XX 02 96 c8` | Cars → Reception | Status reporting |
| **CONTROLLER** | `XX 02 32 c8` | Controllers → Reception | Hall calls, config |
| **INTER_CAR** | `02 XX c8 96` | Reception → Cars | Coordination |
| **CONTROLLER_CMD** | `02 XX c8 32` | Reception → Controllers | Commands |

Where `XX` = Car ID byte (0x11, 0x12, 0x13, or 0x21).

### CAR_STATUS Format

```
byte[0]   = Car ID (0x11, 0x12, 0x13, 0x21)
byte[1:4] = 02 96 c8 (fixed)
byte[4]   = Packet type (0x22, 0x7c, 0x20, etc.)
byte[5+]  = Type-specific payload
```

### CONTROLLER Format

```
byte[0]   = Car ID (0x11 or 0x21 only - group controllers)
byte[1:4] = 02 32 c8 (fixed)
byte[4]   = Packet type (0x06, 0x08, 0x27, 0x86)
byte[5+]  = Type-specific payload
```

### Other Formats

**HEARTBEAT** (`XX ff 01 01`): 14-byte keepalive from all cars + .251

**BROADCAST** (`00 00 0X 00`): Configuration broadcasts

---

## Decoded Packet Types

### Type 0x22 - Car Status (PRIMARY)

The main status packet, sent frequently by all cars.

**Length**: 24-28 bytes typical (up to 136 bytes)

| Byte | Meaning | Values |
|------|---------|--------|
| [0] | Car ID | 0x11, 0x12, 0x13, 0x21 |
| [1:4] | Header | 02 96 c8 |
| [4] | Type | 0x22 |
| [5] | Fixed | 0x00 |
| [6] | **Subtype** | 0x12 (normal), 0x14 (selection active), 0x10 (rare idle) |
| [7] | Counter | Increments ~500ms |
| [8] | **Motion** | See motion states below |
| [9] | **Direction/Status** | See direction encoding below |
| [10:12] | Fixed | 0x00 |
| [12] | **Current Floor** | Internal encoding |
| [13] | **Motion Phase** | 4-phase indicator: 0x83=at-floor, 0xc0=in-transit, 0xc2=approaching, 0xc3=transition |
| [14:15] | **Encoder Position** | Absolute encoder tape marker, fixed per (car, floor) pair |
| [16] | **Floor Zone** | 0x00=low, 0x01=mid-low, 0x02=mid-high, 0x03=high |
| [17:19] | Constants | byte[17]=0x00, bytes[18:19]=0x00 0x20 |
| [20:22] | **Floor Display** | ASCII ("20", "37") |
| [22] | Floor copy | Matches [12] |

**Extended packets** (28+ bytes): Appear when floor selection is active.

#### Motion States (byte[8])

| Value | State | Direction |
|-------|-------|-----------|
| 0x00 | Stopped | - |
| 0x01/0x02 | Aligning | Up/Down |
| 0x05/0x06 | Leveling | Up/Down |
| 0x08 | Pre-depart | Down |
| 0x09/0x0A | Door locked | Up/Down |
| 0x0D/0x0E | Brake release | Up/Down |
| 0x15/0x16 | Slowing | Up/Down |
| 0x1D/0x1E | Moving | Up/Down |
| 0x20 | (undocumented) | - |
| 0x21/0x22 | (undocumented) | - |
| 0x25/0x26 | (undocumented) | - |

**Pattern**: Odd = UP, Even = DOWN

**Arrival sequence**: `moving` → `slowing` → `leveling` → `aligning` → `stopped`
**Departure sequence**: `stopped` → [`pre_depart`] → `door_locked` → `moving`

**Aligning (0x01/0x02)**: Final mechanical floor alignment phase. Fires for 99.1% of all stops including parking/repositioning — NOT a door indicator. **Door state is decoded from Type 0x20 byte[8] instead** (see below).

**Door locked (0x09/0x0A)**: Doors locked, preparing for departure. 100% of parking departures use this state. Type 0x20 confirms doors are already locked before this state appears.

**Pre-depart (0x08)**: Rare pre-departure transition state (only 2 occurrences in capture). Doors already locked per Type 0x20.

**Undocumented states (0x2x range)**: Occur primarily at F1 (lobby), possibly parking/idle related. Treated as `stopped` in decoder.

**Designated parking floors**: F1 (primary), F10, F31.

#### Direction & Service (byte[9])

Three direction types are encoded in byte[8] and byte[9]:

- **Direction** (byte[8]): Physical movement direction derived from motion state. Odd values = up, even values = down, 0x00 = stopped.

- **Travel Direction** (byte[9] upper nibble): The car's committed travel direction. Maintains direction until reversal. A car can be physically stopped but still have travel direction UP or DOWN.

- **Service Direction** (byte[9] lower bits): Which hall call direction the car is responding to. Determines which hall call light turns off on arrival.

**byte[9] encoding:**

| Value | Binary | Travel Direction | Service Direction |
|-------|--------|------------------|-------------------|
| 0x80 | 10000000 | Stopped | None |
| 0xc0 | 11000000 | Neutral | None |
| 0xc1 | 11000001 | Neutral | UP |
| 0xc2 | 11000010 | Neutral | DOWN |
| 0xd0 | 11010000 | UP | None |
| 0xd1 | 11010001 | UP | UP |
| 0xd2 | 11010010 | UP | DOWN |
| 0xe0 | 11100000 | DOWN | None |
| 0xe1 | 11100001 | DOWN | UP |
| 0xe2 | 11100010 | DOWN | DOWN |

**Bit encoding:**
- **Bits 7-4**: Travel direction — 0x80/0xc0 = Stopped, 0xd0 = UP, 0xe0 = DOWN
- **Bits 0-1**: Service direction — 0x00 = None, 0x01 = Serving UP, 0x02 = Serving DOWN, 0x03 = Never observed

**Service direction correlations:**

| Bits | Meaning | Correlation |
|------|---------|-------------|
| 01 | Serving UP | 83% occurs with travel UP |
| 10 | Serving DOWN | 84% occurs with travel DOWN |

**Example scenarios:**

| Scenario | Direction | Travel | Service |
|----------|-----------|--------|---------|
| Idle at floor | None | Stopped | None |
| Going up to pick up UP caller | Up | Up | Up |
| Going up to pick up DOWN caller | Up | Up | Down |
| Stopped at floor, more UP calls above | None | Up | Up |
| Repositioning (no calls) | Up/Down | Up/Down | None |

#### Additional Type 0x22 Bytes

**byte[6] — Subtype / Selection Indicator:**

| Value | Meaning | Frequency |
|-------|---------|-----------|
| 0x12 | Normal (no active selection) | ~93% |
| 0x14 | Selection active | ~6% |
| 0x10 | Rare idle state | ~0.6% (only outside selections) |

**byte[13] — Motion Phase (simplified 4-phase):**

| Value | Phase | Correlation |
|-------|-------|-------------|
| 0x83 | At-floor | stopped 100%, aligning 100% |
| 0xc0 | In-transit | moving 97-98% |
| 0xc2 | Approaching | ~3 floors before stop |
| 0xc3 | Transition | leveling 100%, first 1-2 move packets |
| 0x81 | Departure transition | Rare |

**Arrival sequence:** `0xc0` → `0xc2` → `0xc3` → `0x83`
**Departure sequence:** `0x83` → `0xc3` → `0xc0`

**bytes[14:15] — Encoder Position Marker:**

- Absolute encoder tape position — fixed per (car, floor) pair
- 100% reproducible across visits (perfectly identical on repeated traversals)
- Non-monotonic encoding (scrambled), per-car unique values
- ~1 marker change per floor at cruise speed, 3-4 during acceleration
- Used by controller for floor alignment
- Speed estimation: marker transitions ~0.88s apart at cruise; stretching indicates deceleration
- Near F1: 3-4 sub-floor markers before byte[12] floor value changes, providing early movement detection

**byte[16] — Floor Zone (4 zones):**

| Value | Zone | Floors |
|-------|------|--------|
| 0x00 | Low | F1-F7 |
| 0x01 | Mid-Low | F11-F19 |
| 0x02 | Mid-High | F28-F31 |
| 0x03 | High | F40-F42 |

Transition floors show overlap during transit.

**bytes[17:19] — Constants:**

- byte[17] = always `0x00`
- bytes[18:19] = always `0x00 0x20`

#### Parking Detection

- Parking = `byte[8]` in [0x09, 0x0a] (door locked) AND `byte[9]` = 0x80 (no service direction)
- Detects when car locks doors to reposition WITHOUT responding to any call

#### 38-byte Variant with Embedded Unlock Status

When floors are unlocked (badge scan), the car sends 38-byte Type 0x22 packets containing an embedded floor unlock bitmask at bytes[32:38]. This uses the same encoding as Type 0x7c (see below). The embedded header at bytes[28:31] is `7c 00 06`.

**Note:** This mask shows UNLOCKED floors, NOT selected floors. Use Type 0x02 for selections.

---

### Type 0x7c - Floor Lock Status

Per-car floor access control. Indicates which floors can be pressed.

**Length**: 14 bytes

| Byte | Meaning |
|------|---------|
| [0:5] | Header (car + 02 96 c8 7c 00) |
| [6] | Subtype (0x06) |
| [7] | Counter |
| [8:14] | **Floor bitmask** (6 bytes = 48 bits) |

**Bitmask encoding**:
- bit = 0: Floor UNLOCKED
- bit = 1: Floor LOCKED
- Bit N = floor N+1

**Common patterns**:

| Mask | Meaning |
|------|---------|
| `feffffffffff` | Default: only floor 1 unlocked |
| `0000000000fe` | Badge scan: floors 1-41 unlocked |

**Badge scan detection**: Count unlocked floors. If >5 suddenly unlock, a badge was scanned. Timeout is ~7 seconds.

**Note**: Floor unlock also occurs on arrival (door opening) when the car reaches a destination floor. The unlock mask is NOT specific to badge scans - it reflects current floor access permissions.

---

### Type 0x06 - Hall Calls UP (CONTROLLER)

Bank UP hall calls from group controllers (Cars 1 and 4 only).

**Length**: 10-14 bytes typical (can be 68+ bytes with aggregated data)

| Byte | Meaning |
|------|---------|
| [0] | Car ID (0x11 or 0x21) |
| [1:4] | Header (02 32 c8) |
| [4] | Type (0x06) |
| [5] | Fixed (0x00) |
| [6] | **Mask length** (0x02, 0x04, or 0x06) |
| [7] | Counter |
| [8:8+N] | **Hall call bitmask** (N = byte[6]) |

**MASK LENGTH (byte[6])** - Same pattern as Type 0x02:

| byte[6] | Packet Length | Floors Covered |
|---------|---------------|----------------|
| 0x02 | 10 bytes | F1-16 (bytes[8:10]) |
| 0x04 | 12 bytes | F1-32 (bytes[8:12]) |
| 0x06 | 14 bytes | F1-42 (bytes[8:14]) |

**IMPORTANT:** Only decode bytes[8:8+mask_len] as floor data. Longer packets (28, 68, 132 bytes) contain aggregated/repeated data in the extra bytes - ignore anything beyond the mask length.

```python
# Correct decoding using byte[6] mask length
mask_len = payload[6]  # 0x02, 0x04, or 0x06
floor_data = payload[8:8+mask_len]
# Ignore any bytes beyond this range
```

**Encoding**:

Uses PHYSICAL floor numbers internally. Building floor 13 is skipped, so:
- Physical 1-12 = Building 1-12
- Physical 13+ = Building 14+ (add 1)
- **Max valid**: Physical 41 = Building 42

```python
def physical_to_building(p):
    return p if p < 13 else p + 1

# bytes[8:10] main bitmask:
#   bits 8-15: physical = bit - 7  (physical 1-8)
#   bits 0-7:  physical = bit + 9  (physical 9-16)
#
# bytes[10:12] extra1 (if present):
#   bits 8-15: physical = bit + 9  (physical 17-24)
#   bits 0-7:  physical = bit + 25 (physical 25-32)
#
# bytes[12:14] extra2 (if valid - see warning above):
#   bits 8-15: physical = bit + 25 (physical 33-40)
#   bit 0 ONLY: physical 41 = building 42 (bits 1-7 are INVALID)

# Examples:
# F9 UP:  bit 0 in bytes[8:10] = physical 9 = building 9  (0x0001)
# F15 UP: bit 5 in bytes[8:10] = physical 14 = building 15 (0x0020)
# F30 UP: bit 4 in bytes[10:12] = physical 29 = building 30
# F41 UP: bit 7 in bytes[12:14] = physical 40 = building 41
```

**IMPORTANT**: Always apply bounds check `1 <= floor <= 42` before accepting decoded floors.

Note: Hall call bits clear when car is ~1 floor away, before actual arrival.

---

### Type 0x08 - Hall Calls DOWN (CONTROLLER)

Bank DOWN hall calls. Uses same encoding as Type 0x06 UP calls.

**Length**: 10-14 bytes typical (same structure as Type 0x06)

**Encoding**: Same as Type 0x06 - byte[6] indicates mask length (0x02, 0x04, or 0x06).

```python
def decode_hall_call(payload):
    """Decode hall call bitmask (works for both Type 0x06 and 0x08)."""
    def physical_to_building(p):
        return p if p < 13 else p + 1

    if len(payload) < 10:
        return []

    # byte[6] indicates mask length (0x02, 0x04, or 0x06)
    mask_len = payload[6]
    if mask_len not in (0x02, 0x04, 0x06):
        mask_len = 0x02  # Fallback to minimal

    floors = []

    # bytes[8:10] - floors 1-16 (physical) - always present
    v = int.from_bytes(payload[8:10], 'big')
    for b in range(8, 16):
        if v & (1 << b):
            floors.append(physical_to_building(b - 7))
    for b in range(0, 8):
        if v & (1 << b):
            floors.append(physical_to_building(b + 9))

    # bytes[10:12] - floors 17-32 (physical) - only if mask_len >= 4
    if mask_len >= 0x04 and len(payload) >= 12:
        v = int.from_bytes(payload[10:12], 'big')
        for b in range(8, 16):
            if v & (1 << b):
                floors.append(physical_to_building(b + 9))
        for b in range(0, 8):
            if v & (1 << b):
                floors.append(physical_to_building(b + 25))

    # bytes[12:14] - floors 33-42 (physical) - only if mask_len >= 6
    if mask_len >= 0x06 and len(payload) >= 14:
        v = int.from_bytes(payload[12:14], 'big')
        for b in range(8, 16):
            if v & (1 << b):
                floor = physical_to_building(b + 25)
                if 1 <= floor <= 42:
                    floors.append(floor)
        if v & 1:  # bit 0 = physical 41 = building 42
            floors.append(42)

    return sorted(set(floors))
```

---

### Type 0x20 - Door State (Authoritative Source)

**This is the authoritative door state source used by the decoder.** Type 0x22's motion byte (byte[8]) only provides mechanical states (aligning, door_locked) which fire for all stops including parking — they do NOT indicate actual door movement. Type 0x20 byte[8] provides 12 distinct values covering the full door lifecycle with sub-phase visibility, even while Type 0x22 reports a single "stopped" state.

The sniffer calls `decode_type0x20_door()` → `update_door_from_type0x20()` which sets `door_states[car_id]` directly, bypassing the Type 0x22 inference state machine. The predictor uses this door state for dwell timer tracking (`door_opened_at`, `door_opening_at`) and ETA calculations.

**Length**: 12 bytes (short), 34-36 bytes (with floor display)

**34-byte variant**:
- bytes[27:30]: ASCII floor display (right-justified, e.g. `"  1"`, `" 42"`)

| Byte | Meaning | Values |
|------|---------|--------|
| [0] | Car ID | 0x11, 0x12, 0x13, 0x21 |
| [1:4] | Header | 02 96 c8 |
| [4] | Type | 0x20 |
| [8] | **Door state** | See table below |
| [10] | **At-floor indicator** | 0x1a = at floor, 0x9a = in transit |

**byte[8] Door State** (confirmed across all 4 cars, 10+ events):

| Value | Mapped State | Phase | Description |
|-------|-------------|-------|-------------|
| 0x9a | closed | transit | Moving between floors |
| 0x99 | closed | arrival | Slowing / leveling at floor |
| 0x11 | opening | door | Door opening |
| 0x01 | open | dwell | Early dwell (just opened) |
| 0x21 | open | dwell | Mid dwell |
| 0x60 | open | dwell | Main dwell (longest phase) |
| 0x62 | closing | door | Pre-close warning (start of close sequence) |
| 0x22 | *(unmapped)* | door | Close initiated — ambiguous, omitted from decoder |
| 0x02 | closing | door | Door closing |
| 0x12 | closed | departure | Door closed, ready to depart |
| 0x98 | closed | idle | Idle / parked |
| 0x18 | closed | idle | Transitional idle (parking floors) |

**Door lifecycle sequence**: `0x9a` → `0x99` → `0x11` → `0x01` → `0x21` → `0x60` → `0x62` → `0x02` → `0x12` → `0x98`

**Decoder mapping** (`TYPE_0x20_DOOR_MAP` in `decoder.py`): The 12 raw values map to 4 states: `closed`, `opening`, `open`, `closing`. The dwell sub-phases (0x01, 0x21, 0x60) all map to `open`. Value 0x22 is omitted (ambiguous) — the state machine holds the previous state.

**byte[10] at-floor indicator**: `0x1a` when car is at a floor (aligned), `0x9a` when in transit between floors. Used by the decoder to distinguish stopped-at-floor vs passing-through.

---

### Type 0x38 - Building Configuration

Periodic beacon with building info.

**Length**: 130 bytes (Bank 1), 136 bytes (Bank 2)

Contains:
- Firmware version (e.g., "V07R08D")
- Building name (fixed-width ASCII, site-specific)
- City (fixed-width ASCII, site-specific)
- Numeric config params (site-specific)

> Values from the test installation are intentionally redacted. Do not publish
> captures or decoded dumps of this packet from your own site without scrubbing it.

---

### Type 0x3e - Device Identity

Device beacon with serial number.

**Length**: 20 bytes (Cars 3-4), 50 bytes (Cars 1-2)

| Car | Serial |
|-----|--------|
| 1 | *(redacted)* |
| 2 | *(redacted)* |
| 3 | *(redacted)* |
| 4 | *(redacted)* |

---

### Other Packet Types

| Type | Format | Purpose |
|------|--------|---------|
| 0x02 | CAR_STATUS | Initial/periodic status |
| 0x1e | CAR_STATUS | Status acknowledgement, sometimes embeds 0x22. **byte[8] bit 3 = Independent Service flag** (`0x10` normal, `0x18` in IS). |
| 0x1f | CAR_STATUS | Extended status, sometimes wraps 0x38. **byte[8] bit 5 = Safe Mode flag** (`0x21`/`0x33` normal, `0x01` in safe mode). |
| 0x27 | CONTROLLER | Type registry from group controllers |
| 0x86 | CONTROLLER | Extended type registry (Car 1 only) |
| 0x80 | CAR_STATUS | Status registers (Cars 3-4) |
| 0xc0 | CAR_STATUS | Status registers part 2 (Car 4) |
| 0xff | Various | ACK/aggregation packets |
| 0xd9 | HEARTBEAT | Keepalive (14 bytes fixed) |

---

### Liveness across data streams (offline detection)

A parked / idle car may go silent on **Type 0x22** specifically while the controller stays alive on the network. Cars 2 and 3 in particular can park and stop emitting motion updates while still producing all of the following:

| Type | When seen on a parked car |
|------|---------------------------|
| 0x1e | Periodic status ack (carries IS flag in byte[8] bit 3) |
| 0x1f | Extended status |
| 0x20 | Door state (authoritative) |
| 0x7c | Floor lock status |
| 0x38 | Building config beacon (~periodic) |
| 0x3e | Device identity beacon |
| 0xff | ACKs/aggregation |
| 0xd9 | 14-byte heartbeat keepalive |

**Implication for offline detection**: watching only Type 0x22 false-positives on parked cars (one was incorrectly flagged offline on 2026-04-30 despite the reception display showing it fine). The sniffer's `state.last_packet_time[car_id]` therefore refreshes on **any** packet from a known car (CAR_STATUS or CONTROLLER format, byte[0] decoded via `decode_car_id`). The 180 s `STALE_TIMEOUT_SECONDS` threshold then means "controller has gone completely silent across every data stream" — the actual condition we want to flag.

The MQTT-side semantics (the `is_offline` field on `elevator/car{N}/status`) are documented in the `mqtt-topics` skill.

---

### Type 0x02 - Floor Selections (CAR_STATUS)

**DISCOVERED 2026-01-25** - In-cabin floor selections encoded as bitmask.

**Length**: Variable (10-136 bytes observed)

**Header**: `[Car_ID] 02 96 c8 02`

| Byte | Meaning |
|------|---------|
| [0] | Car ID (0x11, 0x12, 0x13, 0x21) |
| [1:4] | Header (02 96 c8) |
| [4] | Type (0x02) |
| [5] | Fixed (0x00) |
| [6] | **Mask length** (0x02, 0x04, or 0x06) |
| [7] | Counter |
| [8:8+N] | **Floor selection bitmask** (N = byte[6]) |

**Key discovery**: `byte[6]` indicates floor mask length:
- `0x02` = 2 bytes → floors 1-16
- `0x04` = 4 bytes → floors 1-32
- `0x06` = 6 bytes → floors 1-48

**Bitmask encoding**:
- Each byte covers 8 floors using internal numbering
- bit B in byte[8+i] = internal floor (i*8 + B + 1)
- Building floor = internal + 1 if internal >= 13 (floor 13 skipped)

**Example encodings**:

| Floor | Internal | Byte | Bit | Value |
|-------|----------|------|-----|-------|
| F1 | 1 | [8] | 0 | 0x01 |
| F4 | 4 | [8] | 3 | 0x08 |
| F7 | 7 | [8] | 6 | 0x40 |
| F25 | 24 | [10] | 7 | 0x80 |
| F27 | 26 | [11] | 1 | 0x02 |
| F30 | 29 | [11] | 4 | 0x10 |
| F38 | 37 | [12] | 4 | 0x10 |

**Decoding function**:

```python
def decode_type02_selections(payload):
    """Decode floor selections from Type 0x02 packet."""
    if len(payload) < 10 or payload[1:5] != bytes([0x02, 0x96, 0xc8, 0x02]):
        return []

    # Determine mask range based on packet length
    plen = len(payload)
    if plen >= 46:
        mask = payload[8:14]
    elif plen == 34 or plen == 40:
        mask = payload[8:10]
    else:
        mask = payload[8:min(12, plen)]

    floors = []
    for byte_idx, byte_val in enumerate(mask):
        for bit in range(8):
            if byte_val & (1 << bit):
                internal = byte_idx * 8 + bit + 1
                building = internal if internal < 13 else internal + 1
                if 1 <= building <= 42:
                    floors.append(building)
    return sorted(floors)
```

**Multiple selections**: The bitmask supports multiple floors selected simultaneously (e.g., someone pressing 7, 9, 10 will show all three bits set).

**Timing**: Type 0x02 packets appear ~1 second before to ~2 seconds after button press. Look in a ±2 second window around expected press time.

---

## Appendix

### Reference Constants

```python
# Car ID mapping
CAR_IDS = {0x11: 1, 0x12: 2, 0x13: 3, 0x21: 4}

# Bank assignments
BANK_FOR_CAR = {1: 1, 2: 1, 3: 1, 4: 2}

# Hall call bit offset
HALL_CALL_BIT_OFFSET = 7  # bits 8-15: physical = bit - 7
```

### Files

| File | Purpose |
|------|---------|
| `live_decoder.py` | Real-time decoder with behavioral inference |
| `../decoder.py` | Central protocol decoder (shared with the sniffer) |
| `captures/` | Live capture output directory (git-ignored; captures contain site-identifying data, never publish them) |

### Debugging Decoder Issues

To capture live data for debugging parsing issues in `decoder.py`:

```bash
# Start live capture (requires root for raw sockets)
sudo python3 live_decoder.py --capture captures

# Or specify a custom output directory
sudo python3 live_decoder.py --capture /path/to/output
```

This creates two files in the output directory:

| File | Contents |
|------|----------|
| `capture_YYYYMMDD_HHMMSS.csv` | Raw packets: timestamp, src_ip, dst_ip, hex payload |
| `events_YYYYMMDD_HHMMSS.csv` | Decoded events: timestamp, car, event_type, details |

**Debugging workflow:**

1. Run `--capture` while observing actual elevator behavior (note floors, times)
2. Compare `events_*.csv` against what you observed - look for missing or incorrect events
3. Find the corresponding raw packets in `capture_*.csv` using timestamps
4. Use the hex payload to debug `decoder.py` parsing logic

**Example: Finding a parsing issue**

```python
import csv

# Load raw packets around a known event time
with open('captures/capture_20260125_220000.csv') as f:
    for row in csv.DictReader(f):
        if 'T22:05:30' in row['timestamp']:  # Approximate time
            payload = bytes.fromhex(row['payload'])
            # Manually decode and compare to events file
            print(f"{row['timestamp']} {row['src_ip']}: {row['payload'][:20]}...")
```

