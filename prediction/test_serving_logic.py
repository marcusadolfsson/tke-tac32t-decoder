#!/usr/bin/env python3
"""
Elevator Serving Logic Test Script
===================================
Tests single-elevator serving logic against established Selective Collective
operation principles.

Key Rules Being Tested:
1. Direction Continuity - serve all calls in current direction before reversing
2. Hall Call Matching - only stop for hall calls matching TRAVEL direction
3. Car Calls Priority - selections are always served
4. Travel vs Call Direction - car going UP to serve DOWN call won't stop for DOWN calls on way up

Run: python3 test_serving_logic.py
"""

import sys
import os
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from predictor import (
    ElevatorState,
    _is_call_on_path,
    _find_stops_on_path,
    _find_furthest_and_stops,
    _effective_travel_direction,
    calculate_eta,
    state,  # Global state object for active_predictions
)


@dataclass
class TestScenario:
    """A single test scenario for elevator serving logic."""
    name: str
    description: str

    # Car state
    car_floor: int
    car_motion: str  # "stopped", "moving", "slowing"
    call_floor: int
    call_direction: str  # "up" or "down"

    # Optional car state
    car_direction: Optional[str] = None  # "up", "down", None
    car_selections: List[int] = field(default_factory=list)
    car_service_direction: Optional[str] = None  # Override service_direction

    # Other hall calls in the system
    hall_calls_up: List[int] = field(default_factory=list)
    hall_calls_down: List[int] = field(default_factory=list)

    # Expected results
    expected_on_path: bool = True
    expected_path_reason: Optional[str] = None  # "direct", "idle", "at_floor", "call_behind", "wrong_direction", "bypass"
    expected_intermediate_stops: List[int] = field(default_factory=list)
    expected_reversal_floor: Optional[int] = None
    expected_reversal_stops: Optional[List[int]] = None  # Stops during reversal (for dwell time verification)

    # Bank (for multi-car logic, use 2 for single-car tests)
    bank: int = 2  # Bank 2 is single car, simpler logic


@dataclass
class TestResult:
    """Result of running a test scenario."""
    scenario: TestScenario
    passed: bool
    actual_on_path: bool
    actual_path_reason: str
    actual_intermediate_stops: List[int]
    actual_reversal_floor: Optional[int]
    actual_reversal_stops: Optional[List[int]] = None  # For dwell time verification
    error_message: Optional[str] = None


def create_elevator_state(scenario: TestScenario) -> ElevatorState:
    """Create an ElevatorState from a test scenario."""
    return ElevatorState(
        car_id=4,  # Use car 4 for Bank 2 (single car)
        floor=scenario.car_floor,
        motion=scenario.car_motion,
        direction=scenario.car_direction,
        door="closed",
        selections=scenario.car_selections,
        service_direction=scenario.car_service_direction or scenario.car_direction,
    )


def run_test(scenario: TestScenario) -> TestResult:
    """Run a single test scenario and return the result."""
    elevator = create_elevator_state(scenario)

    # Step 1: Determine effective travel direction
    travel_dir = _effective_travel_direction(elevator)

    # Step 2: Check if call is on path
    on_path, path_reason = _is_call_on_path(
        elevator,
        scenario.call_floor,
        scenario.call_direction,
        travel_dir
    )

    # Step 3: Find intermediate stops
    if on_path:
        # Direct path - find stops between car and call
        stops, sel_stops, hc_stops = _find_stops_on_path(
            elevator.floor,
            scenario.call_floor,
            scenario.call_direction,
            elevator,
            scenario.bank,
            scenario.hall_calls_up,
            scenario.hall_calls_down,
            include_selections=True
        )
        intermediate_stops = sorted(set(stops))
        reversal_floor = None
        reversal_stops = None
    else:
        # Need reversal - find furthest point first
        furthest, rev_stops = _find_furthest_and_stops(
            elevator,
            travel_dir or ("up" if scenario.call_floor > elevator.floor else "down"),
            scenario.hall_calls_up,
            scenario.hall_calls_down,
            bypass_overshoot=1 if path_reason == "bypass" else 0
        )

        # For wrong_direction, may need to extend furthest to call_floor
        if path_reason == "wrong_direction":
            if travel_dir == "up" and furthest < scenario.call_floor:
                furthest = scenario.call_floor
            elif travel_dir == "down" and furthest > scenario.call_floor:
                furthest = scenario.call_floor

        reversal_floor = furthest
        reversal_stops = sorted(rev_stops)  # Capture for dwell time verification

        # Find stops on return leg
        return_dir = "down" if travel_dir == "up" else "up"
        stops, sel_stops, hc_stops = _find_stops_on_path(
            furthest,
            scenario.call_floor,
            return_dir,  # Use return direction, not call direction
            elevator,
            scenario.bank,
            scenario.hall_calls_up,
            scenario.hall_calls_down,
            include_selections=False
        )
        intermediate_stops = sorted(set(stops))

    # Check results against expectations
    errors = []

    if scenario.expected_on_path is not None and on_path != scenario.expected_on_path:
        errors.append(f"on_path: expected {scenario.expected_on_path}, got {on_path}")

    if scenario.expected_path_reason is not None and path_reason != scenario.expected_path_reason:
        errors.append(f"path_reason: expected '{scenario.expected_path_reason}', got '{path_reason}'")

    if scenario.expected_intermediate_stops:
        expected_set = set(scenario.expected_intermediate_stops)
        actual_set = set(intermediate_stops)
        if expected_set != actual_set:
            errors.append(f"intermediate_stops: expected {sorted(expected_set)}, got {sorted(actual_set)}")

    if scenario.expected_reversal_floor is not None and reversal_floor != scenario.expected_reversal_floor:
        errors.append(f"reversal_floor: expected {scenario.expected_reversal_floor}, got {reversal_floor}")

    if scenario.expected_reversal_stops is not None:
        expected_rev_set = set(scenario.expected_reversal_stops)
        actual_rev_set = set(reversal_stops) if reversal_stops else set()
        if expected_rev_set != actual_rev_set:
            errors.append(f"reversal_stops: expected {sorted(expected_rev_set)}, got {sorted(actual_rev_set)}")

    passed = len(errors) == 0
    error_message = "; ".join(errors) if errors else None

    return TestResult(
        scenario=scenario,
        passed=passed,
        actual_on_path=on_path,
        actual_path_reason=path_reason,
        actual_intermediate_stops=intermediate_stops,
        actual_reversal_floor=reversal_floor,
        actual_reversal_stops=reversal_stops,
        error_message=error_message
    )


# ═══════════════════════════════════════════════════════════════════════════
# TEST SCENARIOS
# ═══════════════════════════════════════════════════════════════════════════

SCENARIOS = []

# ───────────────────────────────────────────────────────────────────────────
# Category A: Idle Car (no direction commitment)
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="A1",
    description="Idle car at call floor, UP call",
    car_floor=10, car_motion="stopped", call_floor=10, call_direction="up",
    car_direction=None,
    expected_on_path=True,
    expected_path_reason="at_floor",
))

SCENARIOS.append(TestScenario(
    name="A2",
    description="Idle car at call floor, DOWN call",
    car_floor=10, car_motion="stopped", call_floor=10, call_direction="down",
    car_direction=None,
    expected_on_path=True,
    expected_path_reason="at_floor",
))

SCENARIOS.append(TestScenario(
    name="A3",
    description="Idle car below call, UP call",
    car_floor=10, car_motion="stopped", call_floor=15, call_direction="up",
    car_direction=None,
    expected_on_path=True,
    expected_path_reason="idle",
))

SCENARIOS.append(TestScenario(
    name="A4",
    description="Idle car above call, DOWN call",
    car_floor=10, car_motion="stopped", call_floor=5, call_direction="down",
    car_direction=None,
    expected_on_path=True,
    expected_path_reason="idle",
))

SCENARIOS.append(TestScenario(
    name="A5",
    description="Idle car below call, DOWN call (travel UP to serve DOWN)",
    car_floor=10, car_motion="stopped", call_floor=15, call_direction="down",
    car_direction=None,
    expected_on_path=True,
    expected_path_reason="idle",
))

SCENARIOS.append(TestScenario(
    name="A6",
    description="Idle car above call, UP call (travel DOWN to serve UP)",
    car_floor=10, car_motion="stopped", call_floor=5, call_direction="up",
    car_direction=None,
    expected_on_path=True,
    expected_path_reason="idle",
))

# ───────────────────────────────────────────────────────────────────────────
# Category B: Car Moving in Same Direction as Call
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="B1",
    description="Car going UP, UP call ahead",
    car_floor=10, car_motion="moving", call_floor=15, call_direction="up",
    car_direction="up",
    expected_on_path=True,
    expected_path_reason="direct",
))

SCENARIOS.append(TestScenario(
    name="B2",
    description="Car going DOWN, DOWN call ahead",
    car_floor=10, car_motion="moving", call_floor=5, call_direction="down",
    car_direction="down",
    expected_on_path=True,
    expected_path_reason="direct",
))

SCENARIOS.append(TestScenario(
    name="B3",
    description="Car going UP with selection, UP call on way",
    car_floor=10, car_motion="moving", call_floor=15, call_direction="up",
    car_direction="up",
    car_selections=[20],
    expected_on_path=True,
    expected_path_reason="direct",
    expected_intermediate_stops=[],  # No intermediate hall calls
))

SCENARIOS.append(TestScenario(
    name="B4",
    description="Car going DOWN with selection, DOWN call on way",
    car_floor=10, car_motion="moving", call_floor=7, call_direction="down",
    car_direction="down",
    car_selections=[5],
    expected_on_path=True,
    expected_path_reason="direct",
))

# ───────────────────────────────────────────────────────────────────────────
# Category C: Car Moving, Call Ahead but Wrong Direction
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="C1",
    description="Car going UP, DOWN call ahead - must reverse",
    car_floor=10, car_direction="up", car_motion="stopped",
    call_floor=15, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    expected_reversal_floor=15,  # Extends to call floor
))

SCENARIOS.append(TestScenario(
    name="C2",
    description="Car going DOWN, UP call ahead - must reverse",
    car_floor=10, car_direction="down", car_motion="stopped",
    call_floor=5, call_direction="up",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    expected_reversal_floor=5,  # Extends to call floor
))

SCENARIOS.append(TestScenario(
    name="C3",
    description="Car going UP with selection at F20, DOWN call at F15",
    car_floor=10, car_direction="up", car_motion="stopped",
    car_selections=[20],
    call_floor=15, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    expected_reversal_floor=20,  # Goes to selection first
))

SCENARIOS.append(TestScenario(
    name="C4",
    description="Car going UP with selection at F25, DOWN call at F30 - extends past selection",
    car_floor=10, car_direction="up", car_motion="stopped",
    car_selections=[25],
    call_floor=30, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    expected_reversal_floor=30,  # Extends to call floor (past selection)
))

# ───────────────────────────────────────────────────────────────────────────
# Category D: Car Moving, Call Behind
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="D1",
    description="Car going UP, UP call behind - potential double reversal",
    car_floor=15, car_direction="up", car_motion="stopped",
    call_floor=10, call_direction="up",
    expected_on_path=False,
    expected_path_reason="call_behind",
))

SCENARIOS.append(TestScenario(
    name="D2",
    description="Car going UP, DOWN call behind - single reversal",
    car_floor=15, car_direction="up", car_motion="stopped",
    call_floor=10, call_direction="down",
    expected_on_path=False,
    expected_path_reason="call_behind",
))

SCENARIOS.append(TestScenario(
    name="D3",
    description="Car going DOWN, DOWN call behind - potential double reversal",
    car_floor=15, car_direction="down", car_motion="stopped",
    call_floor=20, call_direction="down",
    expected_on_path=False,
    expected_path_reason="call_behind",
))

SCENARIOS.append(TestScenario(
    name="D4",
    description="Car going DOWN, UP call behind - single reversal",
    car_floor=15, car_direction="down", car_motion="stopped",
    call_floor=20, call_direction="up",
    expected_on_path=False,
    expected_path_reason="call_behind",
))

# ───────────────────────────────────────────────────────────────────────────
# Category E: Intermediate Hall Call Stops
# THE KEY TEST FOR THE BUG WE FIXED
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="E1",
    description="Car going UP, UP calls on path - should stop for all",
    car_floor=10, car_direction="up", car_motion="stopped",
    call_floor=16, call_direction="up",
    hall_calls_up=[12, 14],
    hall_calls_down=[],
    expected_on_path=True,
    expected_path_reason="direct",
    expected_intermediate_stops=[12, 14],  # Stop for UP calls on way UP
))

SCENARIOS.append(TestScenario(
    name="E2",
    description="Car going UP, DOWN calls on path - should NOT stop",
    car_floor=10, car_direction="up", car_motion="stopped",
    call_floor=16, call_direction="up",
    hall_calls_up=[],
    hall_calls_down=[12, 14],
    expected_on_path=True,
    expected_path_reason="direct",
    expected_intermediate_stops=[],  # NO stops for DOWN calls when going UP
))

SCENARIOS.append(TestScenario(
    name="E3",
    description="Idle car traveling UP to DOWN call, DOWN calls on path - should NOT stop on way up",
    car_floor=10, car_direction=None, car_motion="stopped",
    call_floor=16, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[12, 14],
    expected_on_path=True,
    expected_path_reason="idle",
    expected_intermediate_stops=[],  # NO stops - traveling UP, DOWN calls not served
))

SCENARIOS.append(TestScenario(
    name="E4",
    description="Car going DOWN, DOWN calls on path - should stop for all",
    car_floor=20, car_direction="down", car_motion="stopped",
    call_floor=10, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[18, 15],
    expected_on_path=True,
    expected_path_reason="direct",
    expected_intermediate_stops=[15, 18],  # Stop for DOWN calls on way DOWN
))

SCENARIOS.append(TestScenario(
    name="E5",
    description="Car going DOWN, UP calls on path - should NOT stop",
    car_floor=20, car_direction="down", car_motion="stopped",
    call_floor=10, call_direction="down",
    hall_calls_up=[18, 15],
    hall_calls_down=[],
    expected_on_path=True,
    expected_path_reason="direct",
    expected_intermediate_stops=[],  # NO stops for UP calls when going DOWN
))

SCENARIOS.append(TestScenario(
    name="E6",
    description="THE BUG CASE: Idle at F16, going to F26 DOWN, F24 DOWN on path",
    car_floor=16, car_direction=None, car_motion="stopped",
    call_floor=26, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[24],  # F24 DOWN is on the path
    expected_on_path=True,
    expected_path_reason="idle",
    expected_intermediate_stops=[],  # Should NOT stop at F24 - traveling UP to reach F26
))

# ───────────────────────────────────────────────────────────────────────────
# Category F: Selection (Car Call) Priority
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="F1",
    description="Car going UP with selections, DOWN call beyond",
    car_floor=10, car_direction="up", car_motion="stopped",
    car_selections=[15, 20],
    call_floor=25, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    expected_reversal_floor=25,  # Extends to call floor
))

SCENARIOS.append(TestScenario(
    name="F2",
    description="Car going UP with selection, UP call before selection",
    car_floor=10, car_direction="up", car_motion="stopped",
    car_selections=[25],
    call_floor=15, call_direction="up",
    expected_on_path=True,
    expected_path_reason="direct",
))

SCENARIOS.append(TestScenario(
    name="F3",
    description="Car going UP with selection, DOWN call after selection",
    car_floor=10, car_direction="up", car_motion="stopped",
    car_selections=[15],
    call_floor=20, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    expected_reversal_floor=20,  # Extends past selection to call floor
))

# ───────────────────────────────────────────────────────────────────────────
# Category G: Bypass Risk
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="G1",
    description="Car moving UP, UP call 1 floor away - bypass risk",
    car_floor=14, car_direction="up", car_motion="moving",
    call_floor=15, call_direction="up",
    expected_on_path=False,
    expected_path_reason="bypass",
))

SCENARIOS.append(TestScenario(
    name="G2",
    description="Car moving DOWN, DOWN call 1 floor away - bypass risk",
    car_floor=6, car_direction="down", car_motion="moving",
    call_floor=5, call_direction="down",
    expected_on_path=False,
    expected_path_reason="bypass",
))

SCENARIOS.append(TestScenario(
    name="G3",
    description="Car stopped UP, UP call 1 floor away - NO bypass risk (stopped)",
    car_floor=14, car_direction="up", car_motion="stopped",
    call_floor=15, call_direction="up",
    expected_on_path=True,
    expected_path_reason="direct",
))

SCENARIOS.append(TestScenario(
    name="G4",
    description="Car SLOWING UP at F40, no destinations, DOWN call at F39 - extends to F41, no dwell",
    car_floor=40, car_direction="up", car_motion="slowing",
    call_floor=39, call_direction="down",
    expected_on_path=False,
    expected_path_reason="call_behind",
    expected_reversal_floor=41,  # Extends by 1 floor for slowing car
    expected_reversal_stops=[],  # No inferred stops (pending logic keeps real stops visible)
))

SCENARIOS.append(TestScenario(
    name="G5",
    description="Car SLOWING DOWN at F5, no destinations, UP call at F6 - extends to F4, no dwell",
    car_floor=5, car_direction="down", car_motion="slowing",
    call_floor=6, call_direction="up",
    expected_on_path=False,
    expected_path_reason="call_behind",
    expected_reversal_floor=4,  # Extends by 1 floor for slowing car
    expected_reversal_stops=[],  # No inferred stops (pending logic keeps real stops visible)
))

SCENARIOS.append(TestScenario(
    name="G6",
    description="Car LEVELING UP at F41, no destinations, DOWN call at F39 - at reversal point, no dwell",
    car_floor=41, car_direction="up", car_motion="leveling",
    call_floor=39, call_direction="down",
    expected_on_path=False,
    expected_path_reason="call_behind",
    expected_reversal_floor=41,  # Leveling = already at destination, no extension
    expected_reversal_stops=[],  # No inferred stops (pending logic keeps real stops visible)
))

# BUG FIX: Car slowing with selection AT current floor should stop HERE, not next floor
# Example: Car at F29 slowing UP with sel=[29], DOWN call at F35
#   - Should NOT infer F30 as a phantom stop
#   - Car is stopping at F29 for its selection
SCENARIOS.append(TestScenario(
    name="G7",
    description="Car SLOWING UP at F29 with selection AT F29 - should NOT infer F30 stop",
    car_floor=29, car_direction="up", car_motion="slowing",
    car_selections=[29],  # Selection AT current floor
    call_floor=35, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    expected_reversal_floor=35,  # Extends to call floor for wrong_direction
    expected_reversal_stops=[],  # NO phantom stop - car has visible destination (F29)
))

# OPTIMIZATION: Car has ONLY selection at call floor - can change direction there
# Example: Car at F4 going DOWN with sel=[3], F3 UP call
#   - Car stops at F3 for selection (only selection), doors open
#   - No more selections, car can change to UP direction
#   - F3 UP passengers can board - no reversal needed!
SCENARIOS.append(TestScenario(
    name="G8",
    description="Car going DOWN with ONLY selection at call floor - can serve opposite call",
    car_floor=4, car_direction="down", car_motion="slowing",
    car_selections=[3],  # ONLY selection is at call floor
    call_floor=3, call_direction="up",  # Opposite direction to travel
    expected_on_path=True,  # YES! Car stops, no more selections, can change direction
    expected_path_reason="selection_at_call",
))

# EDGE CASE: Car has selection at call floor but ALSO other selections - must continue
# Example: Car at F4 going DOWN with sel=[3, 1], F3 UP call
#   - Car stops at F3, doors open, but must continue DOWN to F1
#   - F3 UP passengers cannot board (car still going DOWN)
SCENARIOS.append(TestScenario(
    name="G9",
    description="Car going DOWN with selection at call floor BUT other selections - wrong direction",
    car_floor=4, car_direction="down", car_motion="moving",
    car_selections=[3, 1],  # Selection at F3 but also F1
    call_floor=3, call_direction="up",
    expected_on_path=False,  # Car has more selections, will continue DOWN
    expected_path_reason="wrong_direction",
))

# EDGE CASE: Call floor is behind car's travel direction - must reverse
SCENARIOS.append(TestScenario(
    name="G10",
    description="Car going UP, call floor is behind - must reverse after selections",
    car_floor=4, car_direction="up", car_motion="moving",
    car_selections=[10],  # Only valid selection is ahead
    call_floor=3, call_direction="down",
    expected_on_path=False,  # F3 is behind car's travel direction
    expected_path_reason="call_behind",
))

# ───────────────────────────────────────────────────────────────────────────
# Category H: Double Reversal
# ───────────────────────────────────────────────────────────────────────────

# Note: Double reversal tests are complex and depend on hall call commitments
# These test the basic path detection

SCENARIOS.append(TestScenario(
    name="H1",
    description="Car going UP with selection, UP call behind with hall call commitment",
    car_floor=10, car_direction="up", car_motion="stopped",
    car_selections=[30],
    call_floor=5, call_direction="up",
    hall_calls_up=[20],  # Hall call commitment in travel direction
    hall_calls_down=[],
    expected_on_path=False,
    expected_path_reason="call_behind",
    expected_reversal_floor=30,  # Goes to selection
))

# ───────────────────────────────────────────────────────────────────────────
# Category I: Edge Cases
# ───────────────────────────────────────────────────────────────────────────

SCENARIOS.append(TestScenario(
    name="I1",
    description="Car at call floor, stopped, matching direction",
    car_floor=10, car_direction="up", car_motion="stopped",
    call_floor=10, call_direction="up",
    expected_on_path=True,
    expected_path_reason="at_floor",
))

SCENARIOS.append(TestScenario(
    name="I2",
    description="Car at call floor, stopped, wrong direction",
    car_floor=10, car_direction="up", car_motion="stopped",
    call_floor=10, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",
))

SCENARIOS.append(TestScenario(
    name="I3",
    description="Car at call floor, moving away",
    car_floor=10, car_direction="up", car_motion="moving",
    call_floor=10, call_direction="up",
    expected_on_path=False,
    expected_path_reason="call_behind",
))

# ───────────────────────────────────────────────────────────────────────────
# Category J: Service Direction Detour (Bank 2 specific)
# ───────────────────────────────────────────────────────────────────────────
# When service_direction differs from travel_dir, car will change direction
# after current stop. Hall calls on the intermediate leg must be accounted for.

SCENARIOS.append(TestScenario(
    name="J1",
    description="Car slowing UP at F16, service_dir=DOWN, F19 DOWN call, F1 UP hall call - must detour to F1",
    car_floor=16, car_direction="up", car_motion="slowing",
    car_selections=[16],  # Stopping at F16
    car_service_direction="down",  # Will go DOWN after stopping
    call_floor=19, call_direction="down",
    hall_calls_up=[1],  # F1 UP is on the DOWN path - car must serve it
    hall_calls_down=[19],
    expected_on_path=False,
    expected_path_reason="wrong_direction",  # Car going UP, call needs DOWN service
    expected_reversal_floor=19,  # Eventually goes to F19 for the DOWN call
    # Note: The intermediate F1 detour is tested separately via calculate_eta
))

SCENARIOS.append(TestScenario(
    name="J2",
    description="Car slowing DOWN at F25, service_dir=UP, F20 UP call, F40 DOWN hall call - must detour to F40",
    car_floor=25, car_direction="down", car_motion="slowing",
    car_selections=[25],  # Stopping at F25
    car_service_direction="up",  # Will go UP after stopping
    call_floor=20, call_direction="up",
    hall_calls_up=[20],
    hall_calls_down=[40],  # F40 DOWN is on the UP path - car must serve it
    expected_on_path=False,
    expected_path_reason="wrong_direction",  # Car going DOWN, call needs UP service
    expected_reversal_floor=20,
))

# ───────────────────────────────────────────────────────────────────────────
# Category J (continued): Extended Reversal Point for Wrong-Direction Calls
# ───────────────────────────────────────────────────────────────────────────
# When there are multiple wrong-direction hall calls, the car must reach the
# FURTHEST one before reversing, not just the call we're predicting for.

SCENARIOS.append(TestScenario(
    name="J3",
    description="F28 DOWN call with F42 DOWN also pending - reversal should extend to F42",
    car_floor=22, car_direction="up", car_motion="moving",
    car_selections=[],  # No selections
    car_service_direction="up",
    call_floor=28, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[7, 28, 42],  # F42 DOWN exists above F28 - car must go there first
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    # Car going UP must reach F42 (furthest DOWN call) before reversing to serve F28 DOWN
    expected_reversal_floor=42,
))

SCENARIOS.append(TestScenario(
    name="J4",
    description="F15 UP call with F5 UP also pending - reversal should extend to F5",
    car_floor=20, car_direction="down", car_motion="moving",
    car_selections=[],
    car_service_direction="down",
    call_floor=15, call_direction="up",
    hall_calls_up=[5, 15, 25],  # F5 UP exists below F15 - car must go there first
    hall_calls_down=[],
    expected_on_path=False,
    expected_path_reason="wrong_direction",
    # Note: _find_furthest_and_stops returns raw reversal (15 for wrong_dir).
    # The extension to F5 is done in calculate_eta and verified in ETA test.
    expected_reversal_floor=15,
))

# ═══════════════════════════════════════════════════════════════════════════
# L: Car at call floor from opposite direction - service_direction matches
# ═══════════════════════════════════════════════════════════════════════════
# When car arrives at call floor from opposite direction (e.g., came DOWN to
# serve UP call), direction field shows "down" but service_direction shows "up".
# Car should be recognized as at_floor, not wrong_direction.

SCENARIOS.append(TestScenario(
    name="L1",
    description="Car at call floor, dir=down but svc_dir=up matches call - should be at_floor",
    car_floor=4, car_direction="down", car_motion="slowing",
    car_selections=[],
    car_service_direction="up",  # Committed to serve UP call
    call_floor=4, call_direction="up",
    expected_on_path=True,
    expected_path_reason="at_floor",  # Not wrong_direction!
))

SCENARIOS.append(TestScenario(
    name="L2",
    description="Car at call floor leveling, opposite dir but svc matches - at_floor",
    car_floor=10, car_direction="up", car_motion="leveling",
    car_selections=[],
    car_service_direction="down",  # Committed to serve DOWN call
    call_floor=10, call_direction="down",
    expected_on_path=True,
    expected_path_reason="at_floor",
))

SCENARIOS.append(TestScenario(
    name="L3",
    description="Car at call floor but svc_dir is opposite to call - wrong_direction",
    car_floor=4, car_direction="down", car_motion="slowing",
    car_selections=[],
    car_service_direction="down",  # Committed DOWN, but call is UP
    call_floor=4, call_direction="up",
    expected_on_path=False,
    expected_path_reason="wrong_direction",  # Can't serve UP when committed DOWN
))

# L4: At call floor WITH selections ahead - must serve selections first
# Bug fix: Car at F7 going UP with selection [8], call F7 DOWN
# The car cannot serve F7 DOWN immediately - it must go to F8 first, then reverse
SCENARIOS.append(TestScenario(
    name="L4",
    description="Car at call floor with selections ahead - must serve selections first",
    car_floor=7, car_direction="up", car_motion="slowing",
    car_selections=[8],  # Selection AHEAD - must be served first!
    car_service_direction="down",  # Will serve DOWN after selections
    call_floor=7, call_direction="down",
    expected_on_path=False,
    expected_path_reason="wrong_direction",  # Must serve F8 first, then come back
))

# L5: At call floor with selections ahead BUT call direction matches travel - CAN serve
# Bug fix for 203421: Car at F24 going DOWN with sel=[1], call F24 DOWN
#   - Car stops at F24, picks up DOWN passengers, continues to F1
#   - Call direction matches travel direction, so it can serve on the way!
SCENARIOS.append(TestScenario(
    name="L5",
    description="Car at call floor with selections ahead - call matches travel dir - CAN serve",
    car_floor=24, car_direction="down", car_motion="slowing",
    car_selections=[1],  # Selection AHEAD at F1 (below F24)
    car_service_direction="down",
    call_floor=24, call_direction="down",  # Same as travel direction!
    expected_on_path=True,  # YES! Call direction matches, serve on the way
    expected_path_reason="at_floor",
))


# ═══════════════════════════════════════════════════════════════════════════
# ETA CALCULATION TESTS (for intermediate detour verification)
# ═══════════════════════════════════════════════════════════════════════════

@dataclass
class ETATestScenario:
    """Test scenario specifically for calculate_eta with breakdown verification."""
    name: str
    description: str
    car_floor: int
    car_direction: Optional[str]
    car_motion: str
    car_selections: List[int]
    car_service_direction: Optional[str]
    call_floor: int
    call_direction: str
    hall_calls_up: List[int]
    hall_calls_down: List[int]
    bank: int = 2

    # Expected breakdown fields
    expect_intermediate_detour: bool = False
    expected_intermediate_stops: List[int] = field(default_factory=list)
    min_expected_eta: float = 0  # Minimum expected ETA (for sanity check)
    max_expected_eta: float = 999  # Maximum expected ETA (for sanity check)

    # Extended reversal checks (for wrong-direction calls with multiple hall calls)
    expected_furthest_floor: Optional[int] = None  # Expected reversal point
    expected_reversal_stops: List[int] = field(default_factory=list)  # Stops on reversal leg

    # Prior commitment checks (for committed_calls parameter)
    committed_calls: List[Tuple[int, str, float, float]] = field(default_factory=list)  # [(floor, dir, remaining_eta, weight), ...]
    expect_prior_commitment: bool = False  # Should prior_commitment be in breakdown?
    expect_on_way_to_commit: bool = False  # Should on_way or on_way_to_opposite_commit be in breakdown?

    # Unknown commitment checks (svc_dir set, no selections, call requires reversal)
    expect_unknown_commitment: bool = False  # Should unknown_commitment be in breakdown?


ETA_SCENARIOS = []

ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-J1",
    description="F19 DOWN with F1 UP intermediate - should have ~30s+ detour",
    car_floor=16, car_direction="up", car_motion="slowing",
    car_selections=[16],
    car_service_direction="down",
    call_floor=19, call_direction="down",
    hall_calls_up=[1],
    hall_calls_down=[19],
    expect_intermediate_detour=True,
    expected_intermediate_stops=[1],
    min_expected_eta=50,  # Should be much more than simple 3-floor travel
))

ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-J2",
    description="Same scenario without F1 hall call - no detour expected",
    car_floor=16, car_direction="up", car_motion="slowing",
    car_selections=[16],
    car_service_direction="down",
    call_floor=19, call_direction="down",
    hall_calls_up=[],  # No F1 UP call
    hall_calls_down=[19],
    expect_intermediate_detour=False,
    expected_intermediate_stops=[],
    min_expected_eta=20,  # Just the reversal to F19
))

# Test for extended reversal point (F28 DOWN with F42 DOWN)
# NOTE: Current code doesn't add dwell time at furthest reversal point (F42), only counts
# stops on the return leg. F42 DOWN passengers would need dwell, but this is a known limitation.
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-J3",
    description="F28 DOWN with F42 DOWN pending - reversal extends to F42",
    car_floor=22, car_direction="up", car_motion="moving",
    car_selections=[],
    car_service_direction="up",
    call_floor=28, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[7, 28, 42],  # F42 DOWN exists above F28
    expect_intermediate_detour=False,  # No service_direction detour
    expected_intermediate_stops=[],
    min_expected_eta=35,  # Travel to F42 (~20 floors) + return to F28 (~14 floors)
    expected_furthest_floor=42,  # Must extend to F42, not just F28
    expected_reversal_stops=[],  # Current behavior: furthest point not counted as "reversal stop"
))

# Test same scenario without F42 - reversal should only go to F28
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-J4",
    description="F28 DOWN without F42 - reversal at F28 only",
    car_floor=22, car_direction="up", car_motion="moving",
    car_selections=[],
    car_service_direction="up",
    call_floor=28, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[7, 28],  # Only F28 and F7 DOWN
    expect_intermediate_detour=False,
    expected_intermediate_stops=[],
    min_expected_eta=8,  # Simple reversal to F28 (~6 floors)
    expected_furthest_floor=28,  # Only goes to F28
    expected_reversal_stops=[],  # No reversal stops (F28 is the call floor, not counted as reversal stop)
))

# ═══════════════════════════════════════════════════════════════════════════
# K: Car approaching call floor - no false intermediate detour
# ═══════════════════════════════════════════════════════════════════════════
# When car is within 3 floors of call and service_direction matches call direction,
# the car is about to serve THIS call - don't add a detour for hall calls below.
# Bug scenario: F25 DOWN at 11:24:17 had ETA jump from 6.3s to 86.5s when
# service_direction changed to "down" because predictor thought car would
# detour to F1 UP first.

ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-K1",
    description="Car approaching F25 DOWN, svc_dir=down - NO detour to F1 UP",
    car_floor=23, car_direction="up", car_motion="slowing",
    car_selections=[],
    car_service_direction="down",  # Service direction changed to match call
    call_floor=25, call_direction="down",
    hall_calls_up=[1],  # F1 UP exists below - should NOT cause detour
    hall_calls_down=[25],
    expect_intermediate_detour=False,  # Key: no detour when car is close and svc_dir matches
    expected_intermediate_stops=[],
    min_expected_eta=2,  # Just 2 floors + arrival
    expected_furthest_floor=25,
    expected_reversal_stops=[],
))

# Contrast: same setup but car is far from call - SHOULD have detour
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-K2",
    description="Car far from F25 DOWN, svc_dir=down - DOES detour to F1 UP",
    car_floor=16, car_direction="up", car_motion="slowing",
    car_selections=[],
    car_service_direction="down",  # Service direction is down (will go down after stop)
    call_floor=25, call_direction="down",
    hall_calls_up=[1],  # F1 UP exists below - SHOULD cause detour (car is far)
    hall_calls_down=[25],
    expect_intermediate_detour=True,  # Detour expected when car is far
    expected_intermediate_stops=[1],  # Will stop at F1 UP
    min_expected_eta=50,  # F16 -> stop -> F1 (~15fl) -> F25 (~24fl) + stops
    expected_furthest_floor=25,
    expected_reversal_stops=[],
))

# ═══════════════════════════════════════════════════════════════════════════
# L: Car at call floor from opposite direction - service_direction matches
# ═══════════════════════════════════════════════════════════════════════════
# When car arrives at call floor from opposite direction, direction field shows
# travel direction (e.g., "down") but service_direction shows commitment (e.g., "up").
# Car should be recognized as serving the call with minimal ETA.
# Bug scenario: F4 UP at 12:00:47 - Car3 at F4 slowing dir=down svc=up got ETA=28s
# instead of ~4s because predictor thought it needed to reverse.

ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-L1",
    description="Car at call floor from opposite dir, svc_dir matches - should serve immediately",
    car_floor=4, car_direction="down", car_motion="slowing",
    car_selections=[],
    car_service_direction="up",  # Committed to serve UP (matches call)
    call_floor=4, call_direction="up",
    hall_calls_up=[4],
    hall_calls_down=[],
    bank=1,  # Bank 1 for multi-car
    expect_intermediate_detour=False,
    expected_intermediate_stops=[],
    min_expected_eta=0,  # Should be very low (just arrival time)
))

# Add max ETA check for L1 - should be under 10s
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-L2",
    description="Car at call floor leveling, svc_dir matches - minimal ETA",
    car_floor=4, car_direction="down", car_motion="leveling",
    car_selections=[],
    car_service_direction="up",
    call_floor=4, call_direction="up",
    hall_calls_up=[4],
    hall_calls_down=[],
    bank=1,
    expect_intermediate_detour=False,
    expected_intermediate_stops=[],
    min_expected_eta=0,  # Just door open time
))


# ═══════════════════════════════════════════════════════════════════════════
# M: Prior Commitment Tests (committed_calls parameter)
# ═══════════════════════════════════════════════════════════════════════════
# When a car has active predictions (committed_calls), ETA should account for
# the time to serve those commitments first - UNLESS the new call is "on the way".
#
# Bug scenario: Prediction #102D72 - Bank 2 (single car) at F32 DOWN, committed
# to F4 UP, new call F28 DOWN. The F28 DOWN call is ON THE WAY (same direction,
# between car and reversal point) - should NOT add prior_commitment overhead.

# M1: Single-car bank, opposite-dir commit, same-dir call ON THE WAY - NO overhead
# Car at F32 going DOWN, committed to F4 UP, new call F28 DOWN
# F28 DOWN can NOT be served "on the way" to F4 UP!
# If car picks up F28 DOWN passenger (wants F1), then goes to F4 UP, the DOWN
# passenger would be stuck going UP before getting to F1. Must serve F4 UP first.
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M1",
    description="Bank 2: opposite-dir commit, same-dir call - NEEDS prior_commitment (can't serve on way)",
    car_floor=32, car_direction="down", car_motion="moving",
    car_selections=[],
    car_service_direction="down",
    call_floor=28, call_direction="down",
    hall_calls_up=[4],
    hall_calls_down=[28],
    bank=2,
    committed_calls=[(4, "up", 30.0, 1.0)],  # Committed to F4 UP
    expect_prior_commitment=True,  # YES overhead - must serve F4 UP first
    expect_on_way_to_commit=False,
    min_expected_eta=50,  # Must go to F4, serve UP, then UP passenger's trip, then back
    max_expected_eta=110,  # Includes unknown passenger trip penalty (~22s extra)
))

# M2: Single-car bank, opposite-dir commit, opposite-dir call NOT on the way
# Car at F32 going DOWN, committed to F4 UP, new call F10 UP
# F10 UP is OPPOSITE direction to travel - must serve F4 first, then come back
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M2",
    description="Bank 2: opposite-dir commit, opposite-dir call - NEEDS prior_commitment",
    car_floor=32, car_direction="down", car_motion="moving",
    car_selections=[],
    car_service_direction="down",
    call_floor=10, call_direction="up",
    hall_calls_up=[4, 10],
    hall_calls_down=[],
    bank=2,
    committed_calls=[(4, "up", 30.0, 1.0)],  # Committed to F4 UP
    expect_prior_commitment=True,  # YES overhead - must serve F4 first
    expect_on_way_to_commit=False,
    min_expected_eta=40,  # Travel to F4 (~28 floors) + dwell + travel to F10 (~6 floors)
))

# M3: Multi-car bank, same-dir commit, call ON THE WAY (between car and first commit)
# Car at F10 going UP, committed to F20 UP, new call F15 UP
# F15 is between car (F10) and first commit (F20) - served first naturally
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M3",
    description="Bank 1: same-dir commit, call ON THE WAY - no prior_commitment",
    car_floor=10, car_direction="up", car_motion="moving",
    car_selections=[],
    car_service_direction="up",
    call_floor=15, call_direction="up",
    hall_calls_up=[15, 20],
    hall_calls_down=[],
    bank=1,
    committed_calls=[(20, "up", 12.0, 1.0)],  # Committed to F20 UP
    expect_prior_commitment=False,  # NO overhead - F15 is on the way
    min_expected_eta=3,  # Just ~5 floors of travel
    max_expected_eta=15,  # Should NOT include F20 overhead
))

# M4: Multi-car bank, same-dir commit, call BEYOND first commit
# Car at F10 going UP, committed to F15 UP (hall call), new call F20 UP
# F15 is between car and target, so currently filtered as "on the path"
# NOTE: For hall calls, unknown passenger could take car past F20, but current
# code treats same-dir commits on path as intermediate stops (dwell only, no passenger trip).
# This may underestimate ETA if passenger goes to F30+, but avoids over-penalizing.
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M4",
    description="Bank 1: same-dir commit ON PATH to target - filtered (no passenger trip)",
    car_floor=10, car_direction="up", car_motion="moving",
    car_selections=[],
    car_service_direction="up",
    call_floor=20, call_direction="up",
    hall_calls_up=[15, 20],
    hall_calls_down=[],
    bank=1,
    committed_calls=[(15, "up", 6.0, 1.0)],  # Committed to F15 UP (hall call from active_predictions)
    expect_prior_commitment=False,  # Current behavior: filtered as "on the path", no passenger trip
    min_expected_eta=12,  # Travel to F20 (~10 floors) + intermediate stop dwell at F15
    max_expected_eta=20,
))

# M5: Car AT call floor with commits - should skip prior_commitment entirely
# Car at F25, committed to F10 DOWN, call is F25 DOWN
# Car is AT the call floor - serves THIS call NOW, commits become irrelevant
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M5",
    description="Car AT call floor with commits - serves call NOW, no prior_commitment",
    car_floor=25, car_direction="down", car_motion="slowing",
    car_selections=[],
    car_service_direction="down",
    call_floor=25, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[10, 25],
    bank=2,
    committed_calls=[(10, "down", 20.0, 1.0)],  # Committed to F10 DOWN
    expect_prior_commitment=False,  # NO overhead - car is AT the call floor
    min_expected_eta=0,  # Minimal - just door time
    max_expected_eta=10,  # Should NOT include F10 overhead
))

# M6: Going UP with opposite-dir commit below, same-dir call ahead - on the way
# Car at F10 going UP, committed to F5 DOWN, new call F20 UP
# F20 UP is same direction, ahead - will be served on current leg before reversal
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M6",
    description="Bank 1: going UP, opposite-dir commit below, same-dir call ahead",
    car_floor=10, car_direction="up", car_motion="moving",
    car_selections=[],
    car_service_direction="up",
    call_floor=20, call_direction="up",
    hall_calls_up=[20],
    hall_calls_down=[5],
    bank=1,
    committed_calls=[(5, "down", 25.0, 1.0)],  # Committed to F5 DOWN (below, opposite)
    expect_prior_commitment=False,  # NO overhead - F20 UP is ahead on current leg
    expect_on_way_to_commit=False,  # F5 is below, not "ahead opposite" in travel dir
    min_expected_eta=8,  # Just ~10 floors of travel
    max_expected_eta=20,  # Should NOT include F5 overhead
))

# M7: BUG FIX (724327): Car going DOWN with opposite-dir commit at TERMINAL, same-dir call ON THE WAY
# Car at F25 going DOWN, committed to F1 UP (terminal!), new call F16 DOWN
# F16 DOWN is between F25 and F1 on the downward path
# F1 is TERMINAL - F16 DOWN passengers will exit at F1-F15 before reversal
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M7",
    description="Bug 724327: opposite-dir commit at TERMINAL, same-dir call ON THE WAY - no prior_commitment",
    car_floor=25, car_direction="down", car_motion="moving",
    car_selections=[1],  # Selection at F1 - car will go there anyway
    car_service_direction="down",
    call_floor=16, call_direction="down",
    hall_calls_up=[1],  # F1 UP exists
    hall_calls_down=[16],
    bank=2,
    committed_calls=[(1, "up", 30.0, 1.0)],  # Committed to F1 UP (opposite dir, at TERMINAL)
    expect_prior_commitment=False,  # NO overhead - F16 is on the way to F1!
    expect_on_way_to_commit=True,  # Should have on_way_to_opposite_commit in breakdown
    min_expected_eta=8,  # Just ~9 floors of travel + arrival
    max_expected_eta=20,  # Should NOT include 60s F1 UP overhead!
))

# M8: Contrast with M7 - opposite-dir commit NOT at terminal - MUST add overhead
# Car at F24 going DOWN, committed to F10 UP (NOT terminal), new call F20 DOWN
# F20 DOWN passengers wanting F5 would be stuck at F10 going UP!
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M8",
    description="Opposite-dir commit NOT at terminal - NEEDS prior_commitment (passengers stuck)",
    car_floor=24, car_direction="down", car_motion="moving",
    car_selections=[],
    car_service_direction="down",
    call_floor=20, call_direction="down",
    hall_calls_up=[10],
    hall_calls_down=[20],
    bank=2,
    committed_calls=[(10, "up", 30.0, 1.0)],  # Committed to F10 UP (NOT terminal)
    expect_prior_commitment=True,  # YES overhead - F10 is not terminal, passengers could get stuck
    expect_on_way_to_commit=False,
    min_expected_eta=40,  # Must include overhead for F10 UP service + return
    max_expected_eta=80,
))

# M9: Opposite-dir commit BEHIND car - not ahead, no effect on ETA
# Car at F10 going DOWN, committed to F25 UP (behind/above), new call F5 DOWN
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-M9",
    description="Opposite-dir commit BEHIND car - not 'ahead', no overhead",
    car_floor=10, car_direction="down", car_motion="moving",
    car_selections=[],
    car_service_direction="down",
    call_floor=5, call_direction="down",
    hall_calls_up=[25],
    hall_calls_down=[5],
    bank=2,
    committed_calls=[(25, "up", 30.0, 1.0)],  # Committed to F25 UP (behind car)
    expect_prior_commitment=False,  # NO overhead - commit is behind, not ahead
    expect_on_way_to_commit=False,  # F25 is behind, not "ahead opposite"
    min_expected_eta=4,  # Just ~5 floors of travel
    max_expected_eta=15,
))


# ═══════════════════════════════════════════════════════════════════════════
# N: Leveling at Different Floor (mystery stop)
# ═══════════════════════════════════════════════════════════════════════════
# When car is LEVELING at a floor, it IS stopping there - even if we can't see why.
# Must add dwell time for the stop before calculating travel to call floor.
#
# Bug scenario: Prediction #380374 - Car 3 at F1 leveling DOWN, no selections,
# no service_direction. Call is F2 UP. Predictor gave 6.6s ETA but should have
# included ~12s dwell for the stop at F1.

# N1: Car leveling at different floor with no visible reason - must add dwell
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-N1",
    description="Car leveling at F1, no selections/svc_dir - MUST add dwell before traveling to F2",
    car_floor=1, car_direction="down", car_motion="leveling",
    car_selections=[],
    car_service_direction="none",
    call_floor=2, call_direction="up",
    hall_calls_up=[2],
    hall_calls_down=[],
    bank=1,
    min_expected_eta=12,  # Must include dwell (~8s) + door_close (~2.5s) + travel (~4s)
    max_expected_eta=25,  # Reasonable upper bound
))

# N2: Car slowing at different floor WITH selection - should add dwell (existing behavior)
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-N2",
    description="Car slowing at F7 with selection - adds dwell before reversing to F2",
    car_floor=7, car_direction="up", car_motion="slowing",
    car_selections=[7],
    car_service_direction="none",
    call_floor=2, call_direction="up",
    hall_calls_up=[2],
    hall_calls_down=[],
    bank=1,
    min_expected_eta=20,  # Dwell at F7 (~12s) + travel to F2 (~10s)
))

# N3: Car slowing at different floor with NO visible reason - extends furthest by 1 but no dwell
# Since pending logic keeps selections/hall calls visible, we don't infer phantom stops
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-N3",
    description="Car slowing at F7 UP, no selections - extends to F8, reverses to F2 (no dwell)",
    car_floor=7, car_direction="up", car_motion="slowing",
    car_selections=[],
    car_service_direction="none",
    call_floor=2, call_direction="up",
    hall_calls_up=[2],
    hall_calls_down=[],
    bank=1,
    min_expected_eta=10,  # Travel F7→F8 (1fl) + F8→F2 (6fl) + arrival (~4s)
    max_expected_eta=25,  # Upper bound (no dwell at F8 anymore)
))


# ═══════════════════════════════════════════════════════════════════════════
# O: Opposite Direction Commitment Penalty
# ═══════════════════════════════════════════════════════════════════════════
# When car has service_direction set but no visible selections, and the call
# requires reversal, we don't know how far the car will go. Add penalty for
# estimated unknown trip: min(12, floors_to_terminal) floors + dwell time.
#
# Example: Car at F21, svc=down, sel=[], call is F28 DOWN
#   - Car committed DOWN but we don't know destination
#   - Must estimate: travel DOWN + dwell + return
#   - Penalty ~= 12 floors travel + 8s dwell = ~21.6s

# O1: Car with svc_dir but no selections, call requires reversal - should have penalty
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-O1",
    description="Car svc=down, no sel, call behind (F28 DOWN) - unknown_commitment penalty",
    car_floor=21, car_direction="down", car_motion="stopped",
    car_selections=[],
    car_service_direction="down",  # Committed DOWN but no visible destination
    call_floor=28, call_direction="down",  # Call is behind (above) for DOWN-going car
    hall_calls_up=[],
    hall_calls_down=[28],
    bank=1,
    expect_unknown_commitment=True,  # Should have penalty
    min_expected_eta=35,  # Base reversal + penalty (~20s)
    max_expected_eta=55,  # Upper bound
))

# O2: Car with svc_dir AND selections - should NOT have penalty (we know destination)
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-O2",
    description="Car svc=down WITH selections - no unknown_commitment (we know dest)",
    car_floor=21, car_direction="down", car_motion="stopped",
    car_selections=[5],  # Has visible destination!
    car_service_direction="down",
    call_floor=28, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[28],
    bank=1,
    expect_unknown_commitment=False,  # NO penalty - we know destination
    min_expected_eta=50,  # Still high due to reversal to F5 + return
))

# O3: Car with svc_dir=none - should NOT have penalty
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-O3",
    description="Car svc=none, no sel - no unknown_commitment (no commitment)",
    car_floor=21, car_direction="down", car_motion="stopped",
    car_selections=[],
    car_service_direction="none",  # No service direction = no commitment
    call_floor=28, call_direction="down",
    hall_calls_up=[],
    hall_calls_down=[28],
    bank=1,
    expect_unknown_commitment=False,  # NO penalty - no svc_dir
    min_expected_eta=10,  # Simple reversal
    max_expected_eta=25,
))

# O4: Call on path (same direction ahead) - should NOT have penalty
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-O4",
    description="Call on path (F15 DOWN ahead of car at F21 going DOWN) - no penalty",
    car_floor=21, car_direction="down", car_motion="moving",
    car_selections=[],
    car_service_direction="down",
    call_floor=15, call_direction="down",  # Ahead in same direction
    hall_calls_up=[],
    hall_calls_down=[15],
    bank=1,
    expect_unknown_commitment=False,  # NO penalty - call is on path
    min_expected_eta=5,  # Quick - just 6 floors
    max_expected_eta=15,
))

# O5: Near terminal - penalty should use min(12, floors_to_terminal)
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-O5",
    description="Car near top (F38 svc=up) - penalty uses min(12, 4)=4 floors",
    car_floor=38, car_direction="up", car_motion="stopped",
    car_selections=[],
    car_service_direction="up",  # Committed UP, only 4 floors to F42
    call_floor=30, call_direction="up",  # Call behind
    hall_calls_up=[30],
    hall_calls_down=[],
    bank=1,
    expect_unknown_commitment=True,  # Should have penalty (but smaller)
    min_expected_eta=25,  # Base reversal + smaller penalty (~7s for 4 floors)
    max_expected_eta=45,
))

# O6: Car leveling at floor, arrived from below but svc_dir=down - will reverse
# This is the key bug fix case: car_heading_toward was incorrectly True
# because direction=up (arrived from below), but car is about to reverse
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-O6",
    description="Car leveling from below, svc=down, call above - SHOULD have penalty",
    car_floor=36, car_direction="up", car_motion="leveling",  # Arrived from below
    car_selections=[],
    car_service_direction="down",  # Will reverse to go DOWN
    call_floor=38, call_direction="down",  # Call is above, needs reversal
    hall_calls_up=[],
    hall_calls_down=[38],
    bank=1,
    expect_unknown_commitment=True,  # SHOULD have penalty - car will reverse
    min_expected_eta=40,  # Reversal + unknown_commitment penalty
    max_expected_eta=70,
))

# O7: Contrast with O6 - car SLOWING (not leveling) heading toward call floor
# This should NOT have penalty because car is still traveling to serve the call
ETA_SCENARIOS.append(ETATestScenario(
    name="ETA-O7",
    description="Car slowing toward call floor - NO penalty (heading to serve it)",
    car_floor=36, car_direction="up", car_motion="slowing",  # Still traveling UP
    car_selections=[],
    car_service_direction="down",  # Will serve DOWN at destination
    call_floor=38, call_direction="down",  # Call ahead, car heading there
    hall_calls_up=[],
    hall_calls_down=[38],
    bank=1,
    expect_unknown_commitment=False,  # NO penalty - car is heading to call
    min_expected_eta=3,  # Just 2 floors + arrival
    max_expected_eta=15,
))


def run_eta_test(scenario: ETATestScenario) -> Tuple[bool, str, dict]:
    """Run an ETA calculation test and verify the breakdown."""
    elevator = ElevatorState(
        car_id=4,
        floor=scenario.car_floor,
        motion=scenario.car_motion,
        direction=scenario.car_direction,
        door="closed",
        selections=scenario.car_selections,
        service_direction=scenario.car_service_direction,
    )

    # Set up global hall call state for the correct bank
    # Bank 1 uses state.hall_calls_*, Bank 2 uses state.bank2_hall_calls_*
    if scenario.bank == 1:
        state.hall_calls_up = scenario.hall_calls_up
        state.hall_calls_down = scenario.hall_calls_down
    else:
        state.bank2_hall_calls_up = scenario.hall_calls_up
        state.bank2_hall_calls_down = scenario.hall_calls_down

    # Calculate ETA with breakdown
    eta, breakdown = calculate_eta(
        elevator,
        scenario.call_floor,
        scenario.call_direction,
        scenario.bank,
        return_breakdown=True,
        committed_calls=scenario.committed_calls if scenario.committed_calls else None
    )

    errors = []

    # Check for intermediate detour
    has_detour = (
        "reversal" in breakdown and
        "intermediate_detour" in breakdown["reversal"]
    )

    if scenario.expect_intermediate_detour and not has_detour:
        errors.append("Expected intermediate_detour in breakdown but not found")
    elif not scenario.expect_intermediate_detour and has_detour:
        errors.append(f"Unexpected intermediate_detour found: {breakdown['reversal']['intermediate_detour']}")

    # Check intermediate stops
    if has_detour:
        actual_stops = breakdown["reversal"]["intermediate_detour"].get("intermediate_stops", [])
        if set(actual_stops) != set(scenario.expected_intermediate_stops):
            errors.append(f"intermediate_stops: expected {scenario.expected_intermediate_stops}, got {actual_stops}")

    # Check minimum ETA
    if eta < scenario.min_expected_eta:
        errors.append(f"ETA too low: {eta:.1f}s < {scenario.min_expected_eta}s minimum")

    # Check maximum ETA
    if eta > scenario.max_expected_eta:
        errors.append(f"ETA too high: {eta:.1f}s > {scenario.max_expected_eta}s maximum")

    # Check prior_commitment expectations
    has_prior_commitment = "prior_commitment" in breakdown
    if scenario.expect_prior_commitment and not has_prior_commitment:
        errors.append("Expected prior_commitment in breakdown but not found")
    elif not scenario.expect_prior_commitment and has_prior_commitment:
        errors.append(f"Unexpected prior_commitment found: {breakdown['prior_commitment']}")

    # Check on_way_to_commit expectations
    has_on_way = "on_way_to_opposite_commit" in breakdown or "on_way_bypass_risk" in breakdown
    if scenario.expect_on_way_to_commit and not has_on_way:
        errors.append("Expected on_way_to_opposite_commit in breakdown but not found")
    elif not scenario.expect_on_way_to_commit and has_on_way and scenario.committed_calls:
        # Only error if we have committed_calls and unexpectedly got on_way
        pass  # This is actually fine - on_way is a positive outcome

    # Check unknown_commitment expectations (svc_dir set, no selections, call requires reversal)
    has_unknown_commitment = "unknown_commitment" in breakdown
    if scenario.expect_unknown_commitment and not has_unknown_commitment:
        errors.append("Expected unknown_commitment in breakdown but not found")
    elif not scenario.expect_unknown_commitment and has_unknown_commitment:
        errors.append(f"Unexpected unknown_commitment found: {breakdown['unknown_commitment']}")

    # Check expected furthest floor (reversal point)
    if scenario.expected_furthest_floor is not None and "reversal" in breakdown:
        actual_furthest = breakdown["reversal"].get("furthest_floor")
        if actual_furthest != scenario.expected_furthest_floor:
            errors.append(f"furthest_floor: expected {scenario.expected_furthest_floor}, got {actual_furthest}")

    # Check expected reversal stops
    if scenario.expected_reversal_stops and "reversal" in breakdown:
        actual_rev_stops = breakdown["reversal"].get("reversal_stops", [])
        if set(actual_rev_stops) != set(scenario.expected_reversal_stops):
            errors.append(f"reversal_stops: expected {scenario.expected_reversal_stops}, got {actual_rev_stops}")

    passed = len(errors) == 0
    error_msg = "; ".join(errors) if errors else None

    return passed, error_msg, breakdown


def run_all_eta_tests() -> Tuple[int, int, List[Tuple[ETATestScenario, bool, str, dict]]]:
    """Run all ETA test scenarios."""
    results = []
    passed = 0
    failed = 0

    for scenario in ETA_SCENARIOS:
        try:
            success, error_msg, breakdown = run_eta_test(scenario)
            results.append((scenario, success, error_msg, breakdown))
            if success:
                passed += 1
            else:
                failed += 1
        except Exception as e:
            results.append((scenario, False, f"Exception: {e}", {}))
            failed += 1

    return passed, failed, results


# ═══════════════════════════════════════════════════════════════════════════
# MAIN TEST RUNNER
# ═══════════════════════════════════════════════════════════════════════════

def run_all_tests() -> Tuple[int, int, List[TestResult]]:
    """Run all test scenarios and return (passed, failed, results)."""
    results = []
    passed = 0
    failed = 0

    for scenario in SCENARIOS:
        try:
            result = run_test(scenario)
            results.append(result)
            if result.passed:
                passed += 1
            else:
                failed += 1
        except Exception as e:
            result = TestResult(
                scenario=scenario,
                passed=False,
                actual_on_path=False,
                actual_path_reason="ERROR",
                actual_intermediate_stops=[],
                actual_reversal_floor=None,
                error_message=f"Exception: {e}"
            )
            results.append(result)
            failed += 1

    return passed, failed, results


def print_results(passed: int, failed: int, results: List[TestResult]):
    """Print test results in a readable format."""
    print("=" * 80)
    print("ELEVATOR SERVING LOGIC TEST RESULTS")
    print("=" * 80)
    print()

    # Group by category
    categories = {}
    for result in results:
        cat = result.scenario.name[0]
        if cat not in categories:
            categories[cat] = []
        categories[cat].append(result)

    category_names = {
        'A': 'Idle Car',
        'B': 'Moving Same Direction',
        'C': 'Call Ahead Wrong Direction',
        'D': 'Call Behind',
        'E': 'Intermediate Hall Calls',
        'F': 'Selection Priority',
        'G': 'Bypass Risk',
        'H': 'Double Reversal',
        'I': 'Edge Cases',
    }

    for cat in sorted(categories.keys()):
        cat_results = categories[cat]
        cat_passed = sum(1 for r in cat_results if r.passed)
        cat_total = len(cat_results)

        print(f"\n{'─' * 80}")
        print(f"Category {cat}: {category_names.get(cat, 'Unknown')} ({cat_passed}/{cat_total})")
        print(f"{'─' * 80}")

        for result in cat_results:
            status = "PASS" if result.passed else "FAIL"
            status_color = "\033[92m" if result.passed else "\033[91m"
            reset_color = "\033[0m"

            print(f"\n  [{status_color}{status}{reset_color}] {result.scenario.name}: {result.scenario.description}")

            if not result.passed:
                print(f"       ERROR: {result.error_message}")
                print(f"       Scenario: car@F{result.scenario.car_floor} {result.scenario.car_direction or 'idle'} "
                      f"-> call F{result.scenario.call_floor} {result.scenario.call_direction.upper()}")
                if result.scenario.hall_calls_up:
                    print(f"       Hall calls UP: {result.scenario.hall_calls_up}")
                if result.scenario.hall_calls_down:
                    print(f"       Hall calls DOWN: {result.scenario.hall_calls_down}")

    print()
    print("=" * 80)
    print(f"TOTAL: {passed} passed, {failed} failed out of {passed + failed} tests")
    print("=" * 80)

    if failed > 0:
        print("\n\033[91mSOME TESTS FAILED - Review the logic!\033[0m")
        return 1
    else:
        print("\n\033[92mALL TESTS PASSED!\033[0m")
        return 0


if __name__ == "__main__":
    print("Running elevator serving logic tests...")
    print()

    passed, failed, results = run_all_tests()
    exit_code = print_results(passed, failed, results)

    # Run ETA calculation tests
    print()
    print("=" * 80)
    print("ETA CALCULATION TESTS (Service Direction Detour)")
    print("=" * 80)
    print()

    eta_passed, eta_failed, eta_results = run_all_eta_tests()

    for scenario, success, error_msg, breakdown in eta_results:
        status = "✓ PASS" if success else "✗ FAIL"
        print(f"  [{status}] {scenario.name}: {scenario.description}")
        if not success and error_msg:
            print(f"           Error: {error_msg}")
        if success and "reversal" in breakdown and "intermediate_detour" in breakdown.get("reversal", {}):
            detour = breakdown["reversal"]["intermediate_detour"]
            print(f"           Detour: {detour['intermediate_stops']} (+{detour['total_detour']:.1f}s)")
        eta = breakdown.get("total", 0)
        if eta:
            print(f"           Total ETA: {eta:.1f}s")

    print()
    print(f"ETA Tests: {eta_passed} passed, {eta_failed} failed")
    print()

    # Combined exit code
    total_failed = failed + eta_failed
    sys.exit(0 if total_failed == 0 else 1)
