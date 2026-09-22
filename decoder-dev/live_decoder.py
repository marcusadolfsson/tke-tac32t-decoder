#!/usr/bin/env python3
"""
Real-time elevator packet decoder for TKS TAC32T system.

Decodes:
- Floor selections: Type 0x02 bitmask
- Hall calls UP: Type 0x06
- Hall calls DOWN: Type 0x08
- Badge scans: Type 0x7c with many floors unlocked
- Movement reason: Type 0x22 byte[9] bits 0-1 (hall call, selection, or parking)
- Car status: Position, motion, door state (Type 0x22)

Capture mode (--capture):
- Saves raw packets to CSV file for later analysis
- Saves decoded events/annotations to separate file
"""

import socket
import struct
import time
import json
import csv
import os
from collections import defaultdict
from datetime import datetime
from dataclasses import dataclass, field
from typing import Dict, Set, Optional, List

# Import shared protocol functions from central decoder
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from decoder import (
    CAR_ID_MAP, CAR_TO_BANK,
    decode_floor, physical_to_building,
    decode_hall_call_bitmask, get_hall_call_change_key, decode_type02_selections,
    decode_motion_state, decode_service_direction, decode_parking_status,
    update_parking_state, set_parking_started,
)

# ============================================================================
# CONSTANTS
# ============================================================================

CAR_NAMES = {1: 'Car1', 2: 'Car2', 3: 'Car3', 4: 'Car4'}

# Timing windows for behavioral inference
BADGE_SCAN_WINDOW = 30  # seconds - how long after badge scan to consider arrivals as selections
SELECTION_CONFIDENCE_WINDOW = 5  # seconds - high confidence if arrival within this time

# ============================================================================
# STATE TRACKING
# ============================================================================

@dataclass
class CarState:
    """Track state of a single elevator car."""
    car_id: int
    floor: int = 0
    prev_floor: int = 0
    direction: str = 'none'  # 'up', 'down', 'none'
    motion: int = 0
    door_state: str = 'closed'
    last_badge_scan_time: float = 0
    floors_unlocked: int = 1
    last_stop_floor: int = 0
    last_stop_time: float = 0
    has_active_selection: bool = False
    selected_floors: Set[int] = field(default_factory=set)  # Active cabin selections
    floor1_indicator: int = 0  # byte[24] - 0x01 means floor 1 explicitly selected
    is_parking: bool = False  # True when parking detected (byte[8] in CLOSE, byte[9]==0x80)
    was_parking_moving: bool = False  # True while parking car is moving
    arrived_from_parking: bool = False  # Legacy field, kept for compatibility
    movement_reason: str = 'none'  # Service direction: 'up', 'down', 'none'

@dataclass
class HallCallState:
    """Track active hall calls per bank."""
    bank: int
    up_floors: Set[int] = field(default_factory=set)
    down_floors: Set[int] = field(default_factory=set)
    # Track recently served hall calls (cleared within last N seconds)
    # Format: {floor: (direction, clear_time)}
    recent_served: Dict[int, tuple] = field(default_factory=dict)

# How long to remember a cleared hall call (seconds)
HALL_CALL_SERVED_MEMORY = 10

class ElevatorDecoder:
    def __init__(self, verbose=False, capture_dir=None):
        self.verbose = verbose
        self.cars: Dict[int, CarState] = {i: CarState(car_id=i) for i in range(1, 5)}
        self.hall_calls: Dict[int, HallCallState] = {
            1: HallCallState(bank=1),
            2: HallCallState(bank=2),
        }
        self.prev_ctrl_status = defaultdict(int)
        self.start_time = time.time()

        # Capture mode
        self.capture_dir = capture_dir
        self.packet_writer = None
        self.packet_file = None
        self.event_file = None
        self.packet_count = 0

        if capture_dir:
            self._init_capture(capture_dir)

    def _init_capture(self, capture_dir):
        """Initialize capture files."""
        os.makedirs(capture_dir, exist_ok=True)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')

        # Raw packets CSV
        packet_path = os.path.join(capture_dir, f'capture_{timestamp}.csv')
        self.packet_file = open(packet_path, 'w', newline='')
        self.packet_writer = csv.writer(self.packet_file)
        self.packet_writer.writerow(['time_epoch', 'time_relative', 'src_ip', 'dst_ip',
                                      'src_port', 'dst_port', 'payload_hex'])

        # Events/annotations file
        event_path = os.path.join(capture_dir, f'events_{timestamp}.csv')
        self.event_file = open(event_path, 'w', newline='')
        self.event_writer = csv.writer(self.event_file)
        self.event_writer.writerow(['time_epoch', 'time_relative', 'event_type', 'car',
                                    'floor', 'direction', 'confidence', 'details'])

        print(f"Capturing packets to: {packet_path}")
        print(f"Capturing events to: {event_path}")

    def _save_packet(self, payload: bytes, src_ip: str, dst_ip: str,
                     src_port: int, dst_port: int, timestamp: float):
        """Save raw packet to capture file."""
        if self.packet_writer:
            epoch = time.time()
            self.packet_writer.writerow([
                f'{epoch:.6f}',
                f'{timestamp:.6f}',
                src_ip,
                dst_ip,
                src_port,
                dst_port,
                payload.hex()
            ])
            self.packet_count += 1
            # Flush periodically
            if self.packet_count % 100 == 0:
                self.packet_file.flush()

    def _save_event(self, event_type: str, car: int, floor: int,
                    direction: str, confidence: str, details: str, timestamp: float):
        """Save decoded event to annotations file."""
        if self.event_file:
            epoch = time.time()
            self.event_writer.writerow([
                f'{epoch:.6f}',
                f'{timestamp:.6f}',
                event_type,
                car,
                floor,
                direction,
                confidence,
                details
            ])
            self.event_file.flush()

    def close_capture(self):
        """Close capture files."""
        if self.packet_file:
            self.packet_file.close()
            print(f"\nCaptured {self.packet_count} packets")
        if self.event_file:
            self.event_file.close()

    def get_time(self) -> float:
        return time.time() - self.start_time

    def decode_motion(self, motion_byte: int) -> tuple:
        """Decode motion byte to (state, direction)."""
        motion_map = {
            0x00: ('stopped', 'none'),
            0x01: ('aligning', 'up'), 0x02: ('aligning', 'down'),
            0x05: ('leveling', 'up'), 0x06: ('leveling', 'down'),
            0x09: ('door_locked', 'up'), 0x0a: ('door_locked', 'down'),
            0x0d: ('brake_release', 'up'), 0x0e: ('brake_release', 'down'),
            0x15: ('slowing', 'up'), 0x16: ('slowing', 'down'),
            0x1d: ('moving', 'up'), 0x1e: ('moving', 'down'),
        }
        return motion_map.get(motion_byte, ('unknown', 'none'))

    def decode_door_state(self, status_byte: int) -> str:
        """Decode door state from status byte."""
        if status_byte & 0x40:
            return 'moving'
        if status_byte & 0x02:
            return 'closing'
        if status_byte & 0x01:
            return 'opening'
        if status_byte == 0x80:
            return 'closed'
        if status_byte == 0x00:
            return 'open'
        return 'unknown'

    def decode_movement_reason(self, status_byte: int) -> str:
        """Decode service direction from byte[9] bits 0-1.

        These bits indicate SERVICE DIRECTION, not hall vs selection:
        bit 0 = serving UP direction (83% correlation with MOV↑)
        bit 1 = serving DOWN direction (84% correlation with MOV↓)
        Both clear = parking/repositioning (no active service direction)

        Returns: 'up', 'down', 'both', or 'none'
        """
        reason_bits = status_byte & 0x03
        return {
            0x00: 'none',     # Neither - no service direction
            0x01: 'up',       # Serving UP direction
            0x02: 'down',     # Serving DOWN direction
            0x03: 'both',     # Both (rarely seen)
        }.get(reason_bits, 'unknown')

    def decode_travel_direction(self, status_byte: int) -> str:
        """Decode travel direction from byte[9] upper nibble.

        Returns: 'up', 'down', 'neutral', or 'stopped'
        """
        dir_nibble = status_byte & 0xf0
        return {
            0x80: 'stopped',
            0xc0: 'neutral',
            0xd0: 'up',
            0xe0: 'down',
        }.get(dir_nibble, 'unknown')

    def process_type22(self, payload: bytes, timestamp: float) -> Optional[str]:
        """Process Type 0x22 car status packet."""
        if len(payload) < 24:
            return None

        car_id = CAR_ID_MAP.get(payload[0])
        if not car_id:
            return None

        state = self.cars[car_id]
        prev_floor = state.floor

        # Decode fields
        motion = payload[8]
        status = payload[9]
        internal_floor = payload[12]
        building_floor = decode_floor(internal_floor)

        motion_state, direction = decode_motion_state(motion)
        door_state = self.decode_door_state(status)

        # Update state
        state.prev_floor = prev_floor
        state.floor = building_floor
        state.motion = motion
        state.door_state = door_state

        # Track direction based on floor changes
        if building_floor > prev_floor and prev_floor > 0:
            state.direction = 'up'
        elif building_floor < prev_floor and prev_floor > 0:
            state.direction = 'down'

        # Check for active selection (packet length > 26 and byte[6] changes)
        has_selection = len(payload) >= 28 and payload[6] == 0x14
        selection_just_started = has_selection and not state.has_active_selection
        if has_selection != state.has_active_selection:
            state.has_active_selection = has_selection

        travel_direction = self.decode_travel_direction(status)

        # Note: Floor selections are now decoded from Type 0x02 packets (process_type02)
        results = []

        # Parking detection using central decoder
        is_parking_start = decode_parking_status(motion, status)
        service_dir = decode_service_direction(status)

        if is_parking_start and not state.is_parking:
            dir_str = '↓' if motion == 0x0a else '↑'
            self._save_event('PARKING', car_id, building_floor, dir_str, 'high',
                           f'byte[8]=0x{motion:02x}, byte[9]=0x80', timestamp)
            results.append(f"PARKING Car{car_id} F{building_floor}{dir_str}")
            state.is_parking = True
            set_parking_started(car_id)

        # Update parking state machine (central decoder)
        parking_state = update_parking_state(car_id, motion_state, service_dir)

        # Sync local parking flag with central state
        if not parking_state['is_parking']:
            state.is_parking = False

        # Service direction detection (for SERVING↑/↓ events)
        service_dir = self.decode_movement_reason(status)
        is_moving = motion in [0x1d, 0x1e, 0x15, 0x16]  # MOV↑, MOV↓, SLO↑, SLO↓

        if is_moving and not state.is_parking:
            if service_dir != state.movement_reason:
                state.movement_reason = service_dir
                dir_str = {'up': '↑', 'down': '↓'}.get(travel_direction, '')

                if service_dir == 'up':
                    self._save_event('SERVING_UP', car_id, building_floor, travel_direction, 'high',
                                   f'byte[9]=0x{status:02x}', timestamp)
                    results.append(f"SERVING↑ Car{car_id} F{building_floor}{dir_str}")
                elif service_dir == 'down':
                    self._save_event('SERVING_DOWN', car_id, building_floor, travel_direction, 'high',
                                   f'byte[9]=0x{status:02x}', timestamp)
                    results.append(f"SERVING↓ Car{car_id} F{building_floor}{dir_str}")
        elif motion == 0x00:
            # Reset when fully stopped
            state.movement_reason = 'none'
            state.is_parking = False

        # Detect elevator stops (door suppression during parking handled by Type 0x20)
        if motion_state in ['stopped', 'aligning'] and door_state in ['opening', 'open']:
            if state.last_stop_floor != building_floor:
                stop_result = self.on_elevator_stop(car_id, building_floor, state.direction, timestamp)
                if stop_result:
                    results.append(stop_result)

        # Return floor selection results if any
        if results:
            return ' | '.join(results)

        # Only output if verbose or if floor changed significantly
        if self.verbose:
            motion_str = {
                0x00: 'STOP', 0x1d: 'MOV↑', 0x1e: 'MOV↓',
                0x15: 'SLO↑', 0x16: 'SLO↓', 0x0d: 'BRK↑', 0x0e: 'BRK↓',
                0x09: 'CLS↑', 0x0a: 'CLS↓', 0x01: 'OPN↑', 0x02: 'OPN↓',
                0x05: 'LVL↑', 0x06: 'LVL↓',
            }.get(motion, f'm{motion:02x}')
            return f"Car{car_id} F{building_floor:2d} {motion_str}"

        return None

    def process_type02(self, payload: bytes, timestamp: float) -> Optional[str]:
        """Process Type 0x02 packet - Floor Selections (PRIMARY).

        This is the main floor selection decoder. Type 0x02 packets contain
        a bitmask of currently selected floors in bytes[8:N].
        """
        if len(payload) < 10:
            return None

        car_id = CAR_ID_MAP.get(payload[0])
        if not car_id:
            return None

        state = self.cars[car_id]

        # Decode current selections
        current_selections = decode_type02_selections(payload)

        # Compare with previous selections
        prev_selections = state.selected_floors
        added = current_selections - prev_selections
        removed = prev_selections - current_selections

        results = []

        # Report newly selected floors
        if added:
            for floor in sorted(added):
                self._save_event('FLOOR_SELECT', car_id, floor, '', 'high',
                               f'Type 0x02 bitmask', timestamp)
            results.append(f"FLOOR_SELECT Car{car_id} F{sorted(added)}")

        # Report cleared selections (floor reached)
        if removed:
            for floor in sorted(removed):
                self._save_event('SELECT_CLEARED', car_id, floor, '', 'high',
                               f'Type 0x02 bitmask', timestamp)
            results.append(f"SELECT_CLEARED Car{car_id} F{sorted(removed)}")

        # Update state
        state.selected_floors = current_selections

        return ' | '.join(results) if results else None

    def process_type7c(self, payload: bytes, timestamp: float) -> Optional[str]:
        """Process Type 0x7c floor lock packet - detect badge scans."""
        if len(payload) < 14:
            return None

        car_id = CAR_ID_MAP.get(payload[0])
        if not car_id:
            return None

        state = self.cars[car_id]
        floor_mask = payload[8:14]

        # Count unlocked floors (bit=0 means unlocked)
        unlocked = 0
        unlocked_floors = []
        for byte_idx, byte_val in enumerate(floor_mask):
            for bit in range(8):
                floor_internal = byte_idx * 8 + bit
                building_floor = floor_internal + 1 if floor_internal < 12 else floor_internal + 2
                if building_floor > 42:
                    continue
                if not (byte_val & (1 << bit)):
                    unlocked += 1
                    unlocked_floors.append(building_floor)

        # Badge scan = many floors unlocked (more than typical)
        was_locked = state.floors_unlocked <= 5
        now_unlocked = unlocked > 5

        if now_unlocked and was_locked:
            state.last_badge_scan_time = timestamp
            state.floors_unlocked = unlocked
            self._save_event('BADGE_SCAN', car_id, state.floor, '', 'high',
                           f'{unlocked} floors unlocked', timestamp)
            return f"BADGE_SCAN Car{car_id} at F{state.floor} ({unlocked} floors unlocked)"

        state.floors_unlocked = unlocked
        return None

    def process_type06(self, payload: bytes, timestamp: float) -> Optional[str]:
        """Process Type 0x06 controller packet - Bank 1 UP hall calls."""
        if len(payload) < 10:
            return None

        car_id = CAR_ID_MAP.get(payload[0])
        if not car_id:
            return None

        bank = CAR_TO_BANK[car_id]

        # Use central decoder's change key for efficient change detection
        change_key = get_hall_call_change_key(payload)
        key = (bank, 0x06)

        if change_key == self.prev_ctrl_status.get(key):
            return None
        self.prev_ctrl_status[key] = change_key

        # Use central decoder for hall call bitmask decoding
        new_floors = set(decode_hall_call_bitmask(payload))

        prev_floors = self.hall_calls[bank].up_floors
        added = new_floors - prev_floors
        removed = prev_floors - new_floors
        self.hall_calls[bank].up_floors = new_floors

        results = []
        if added:
            for floor in sorted(added):
                self._save_event('HALL_CALL_UP', 0, floor, 'up', 'high',
                               f'Bank{bank}', timestamp)
            results.append(f"HALL_CALL_UP Bank{bank} floors {sorted(added)}")
        if removed:
            for floor in sorted(removed):
                # Record as recently served for cabin selection filtering
                self.hall_calls[bank].recent_served[floor] = ('up', timestamp)
                self._save_event('HALL_CALL_SERVED', 0, floor, 'up', 'high',
                               f'Bank{bank}', timestamp)
            results.append(f"HALL_CALL_SERVED Bank{bank} UP floors {sorted(removed)}")

        return ' | '.join(results) if results else None

    def process_type08(self, payload: bytes, timestamp: float) -> Optional[str]:
        """Process Type 0x08 controller packet - Bank DOWN hall calls."""
        if len(payload) < 10:
            return None

        car_id = CAR_ID_MAP.get(payload[0])
        if not car_id:
            return None

        bank = CAR_TO_BANK[car_id]

        # Use central decoder's change key for efficient change detection
        change_key = get_hall_call_change_key(payload)
        key = (bank, 0x08)

        prev_key = self.prev_ctrl_status.get(key)
        if change_key == prev_key:
            return None
        self.prev_ctrl_status[key] = change_key

        results = []
        hall_calls = self.hall_calls[bank]

        # Use central decoder for hall call bitmask decoding
        current_floors = set(decode_hall_call_bitmask(payload))

        # Detect new DOWN calls
        new_floors = current_floors - hall_calls.down_floors
        if new_floors:
            for floor in new_floors:
                hall_calls.down_floors.add(floor)
                self._save_event('HALL_CALL_DOWN', 0, floor, 'down', 'medium',
                               f'Bank{bank} (experimental)', timestamp)
            results.append(f"HALL_CALL_DOWN Bank{bank} floors {sorted(new_floors)} [experimental]")

        # Detect served DOWN calls
        removed = hall_calls.down_floors - current_floors
        if removed:
            for floor in removed:
                hall_calls.down_floors.discard(floor)
                # Record as recently served for cabin selection filtering
                hall_calls.recent_served[floor] = ('down', timestamp)
                self._save_event('HALL_CALL_SERVED', 0, floor, 'down', 'medium',
                               f'Bank{bank}', timestamp)
            results.append(f"HALL_CALL_SERVED Bank{bank} DOWN floors {sorted(removed)}")

        # Also log raw bits in verbose mode for validation
        if self.verbose and status != 0:
            bits = [b for b in range(16) if status & (1 << b)]
            results.append(f"CTRL_08 raw: status=0x{status:04x} bits={bits}")

        return ' | '.join(results) if results else None

    def on_elevator_stop(self, car_id: int, floor: int, direction: str, timestamp: float) -> str:
        """Called when elevator stops at a floor. Infer event type."""
        state = self.cars[car_id]
        state.last_stop_floor = floor
        state.last_stop_time = timestamp
        bank = CAR_TO_BANK[car_id]

        # Calculate time since badge scan
        time_since_badge = timestamp - state.last_badge_scan_time

        event_type = None
        confidence = 'low'

        # Check if this was a hall call (floor in active hall calls)
        hall_calls = self.hall_calls[bank]
        is_hall_call_up = floor in hall_calls.up_floors and direction == 'up'
        is_hall_call_down = floor in hall_calls.down_floors and direction == 'down'

        # Also check recently served hall calls (cleared before arrival but still relevant)
        # Clean up expired entries first
        expired = [f for f, (d, t) in hall_calls.recent_served.items()
                   if timestamp - t > HALL_CALL_SERVED_MEMORY]
        for f in expired:
            del hall_calls.recent_served[f]

        # Check if this floor was recently a hall call
        recent_entry = hall_calls.recent_served.get(floor)
        is_recent_hall_call = False
        if recent_entry:
            recent_dir, recent_time = recent_entry
            if recent_dir == direction and timestamp - recent_time <= HALL_CALL_SERVED_MEMORY:
                is_recent_hall_call = True

        if is_hall_call_up or is_hall_call_down:
            event_type = 'HALL_ARRIVAL'
            confidence = 'high'
        elif is_recent_hall_call:
            # Hall call that cleared just before arrival
            event_type = 'HALL_ARRIVAL'
            confidence = 'medium'
        elif time_since_badge <= SELECTION_CONFIDENCE_WINDOW:
            event_type = 'CABIN_SELECT'
            confidence = 'high'
        elif time_since_badge <= BADGE_SCAN_WINDOW:
            event_type = 'CABIN_SELECT'
            confidence = 'medium'
        else:
            event_type = 'ARRIVAL'
            confidence = 'low'

        # Format output
        dir_arrow = '↑' if direction == 'up' else ('↓' if direction == 'down' else '')
        badge_info = f" (badge {time_since_badge:.1f}s)" if time_since_badge < 60 else ""

        # Save event for later analysis
        self._save_event(event_type, car_id, floor, direction, confidence,
                        f'badge_delta={time_since_badge:.1f}s', timestamp)

        if event_type == 'CABIN_SELECT':
            return f"CABIN_SELECT Car{car_id} F{floor}{dir_arrow} [{confidence}]{badge_info}"
        elif event_type == 'HALL_ARRIVAL':
            return f"HALL_ARRIVAL Car{car_id} F{floor}{dir_arrow} [{confidence}]"
        else:
            return f"ARRIVAL Car{car_id} F{floor}{dir_arrow}"

    def process_packet(self, data: bytes, src_ip: str, dst_ip: str, timestamp: float) -> Optional[str]:
        """Process a single UDP packet."""
        if len(data) < 5:
            return None

        byte0, byte1, byte2, byte3 = data[0], data[1], data[2], data[3]

        # CAR_STATUS format: XX 02 96 c8
        if byte1 == 0x02 and byte2 == 0x96 and byte3 == 0xc8:
            pkt_type = data[4]
            if pkt_type == 0x02:
                return self.process_type02(data, timestamp)
            elif pkt_type == 0x22:
                return self.process_type22(data, timestamp)
            elif pkt_type == 0x7c:
                return self.process_type7c(data, timestamp)

        # CONTROLLER format: XX 02 32 c8
        elif byte1 == 0x02 and byte2 == 0x32 and byte3 == 0xc8:
            pkt_type = data[4]
            if pkt_type == 0x06:
                return self.process_type06(data, timestamp)
            elif pkt_type == 0x08:
                return self.process_type08(data, timestamp)

        return None

    def run_live(self, interface='ens256'):
        """Run live packet capture."""
        print("=" * 70)
        print("TKS ELEVATOR LIVE DECODER")
        print("=" * 70)
        print("Monitoring events:")
        print("  FLOOR_SELECT    - Cabin floor selection (Type 0x02 bitmask)")
        print("  SELECT_CLEARED  - Selection served/cleared (Type 0x02 bitmask)")
        print("  HALL_CALL_UP    - Bank UP calls (Type 0x06)")
        print("  HALL_CALL_DOWN  - Bank DOWN calls (Type 0x08)")
        print("  BADGE_SCAN      - Badge scan detected (Type 0x7c)")
        print("  MOVING_HALL     - Moving to serve hall call (byte[9] bit 0)")
        print("  MOVING_SELECT   - Moving to serve cabin selection (byte[9] bit 1)")
        print("  PARKING         - Elevator parking/repositioning (byte[9] bits 0-1 clear)")
        print("  HALL_ARRIVAL    - Arrival at floor with active hall call")
        print("")
        if self.capture_dir:
            print(f"CAPTURE MODE: Saving to {self.capture_dir}/")
        print("Press Ctrl+C to stop")
        print("-" * 70)

        sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(0x0003))
        sock.bind((interface, 0))

        try:
            while True:
                packet, addr = sock.recvfrom(65535)

                # Parse Ethernet header
                eth_type = struct.unpack('!H', packet[12:14])[0]
                if eth_type != 0x0800:
                    continue

                # Parse IP header
                ip_header = packet[14:34]
                iph = struct.unpack('!BBHHHBBH4s4s', ip_header)
                protocol = iph[6]
                src_ip = socket.inet_ntoa(iph[8])
                dst_ip = socket.inet_ntoa(iph[9])

                if protocol != 17:
                    continue

                # Parse UDP header
                src_port, dst_port = struct.unpack('!HH', packet[34:38])
                if src_port not in [6010, 7038, 7039] and dst_port not in [6010, 7038, 7039]:
                    continue

                udp_payload = packet[42:]
                timestamp = self.get_time()

                # Save raw packet if in capture mode
                self._save_packet(udp_payload, src_ip, dst_ip, src_port, dst_port, timestamp)

                result = self.process_packet(udp_payload, src_ip, dst_ip, timestamp)

                if result:
                    ts = datetime.now().strftime('%H:%M:%S')
                    print(f'{ts} {result}')

        except KeyboardInterrupt:
            print("\nStopped.")
        finally:
            self.close_capture()
            sock.close()

    def run_replay(self, csv_file='raw-capture/full_capture.csv'):
        """Replay captured packets for offline analysis."""
        import csv

        REFERENCE_EPOCH = 1759498786.0
        print(f"Replaying {csv_file}...")
        print("-" * 70)

        with open(csv_file) as f:
            reader = csv.DictReader(f)
            for row in reader:
                rel_time = float(row['time_epoch']) - REFERENCE_EPOCH
                payload = bytes.fromhex(row['payload_hex'])
                result = self.process_packet(payload, row['src_ip'], row['dst_ip'], rel_time)
                if result:
                    mins = int(rel_time // 60)
                    secs = rel_time % 60
                    print(f'{mins:02d}:{secs:05.2f} {result}')


def main():
    import sys

    verbose = '--verbose' in sys.argv or '-v' in sys.argv

    # Capture mode - save raw packets and events for later analysis
    capture_dir = None
    if '--capture' in sys.argv:
        idx = sys.argv.index('--capture')
        capture_dir = sys.argv[idx + 1] if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith('-') else 'captures'

    decoder = ElevatorDecoder(verbose=verbose, capture_dir=capture_dir)

    if '--replay' in sys.argv:
        idx = sys.argv.index('--replay')
        csv_file = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else 'raw-capture/full_capture.csv'
        decoder.run_replay(csv_file)
    else:
        decoder.run_live()


if __name__ == '__main__':
    main()
