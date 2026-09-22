#!/usr/bin/env python3
"""
ML-based Elevator Dispatch Predictor

Uses LightGBM to predict which car will serve a hall call based on:
- Car states (floor, motion, direction, service_direction, selections, parking)
- Call features (floor, direction, age)
- Computed features (distance, on_path indicators)
- Context (other hall calls, time features)

Training data comes from training_data.jsonl (1-second snapshots with outcomes).
"""

import json
import os
import pickle
from datetime import datetime
from typing import Dict, List, Optional, Tuple
import numpy as np

try:
    import lightgbm as lgb
    HAS_LIGHTGBM = True
except ImportError:
    HAS_LIGHTGBM = False
    print("LightGBM not available - ML predictions disabled")


# Feature encoding maps
MOTION_MAP = {
    "stopped": 0, "moving": 1, "slowing": 2, "leveling": 3,
    "aligning": 4, "door_locked": 5, "brake_release": 6,
    "offline": 7, None: 0, "unknown": 0
}

DIRECTION_MAP = {"up": 1, "down": -1, None: 0, "none": 0}

SVC_DIR_MAP = {"up": 1, "down": -1, "none": 0, None: 0}


class MLPredictor:
    """LightGBM-based dispatch predictor."""

    def __init__(self, model_path: str = "/data/predictor/ml_model.pkl"):
        self.model_path = model_path
        self.model: Optional[lgb.Booster] = None
        self.feature_names: List[str] = []
        self.training_stats: Dict = {}

        # Try to load existing model
        self.load_model()

    def load_model(self) -> bool:
        """Load trained model from disk."""
        if not HAS_LIGHTGBM:
            return False

        if os.path.exists(self.model_path):
            try:
                with open(self.model_path, "rb") as f:
                    data = pickle.load(f)
                    self.model = data["model"]
                    self.feature_names = data["feature_names"]
                    self.training_stats = data.get("stats", {})
                print(f"Loaded ML model: {self.training_stats.get('accuracy', 0):.1%} accuracy on {self.training_stats.get('n_samples', 0)} samples")
                return True
            except Exception as e:
                print(f"Failed to load ML model: {e}")
        return False

    def save_model(self):
        """Save trained model to disk."""
        if self.model is None:
            return

        os.makedirs(os.path.dirname(self.model_path), exist_ok=True)
        with open(self.model_path, "wb") as f:
            pickle.dump({
                "model": self.model,
                "feature_names": self.feature_names,
                "stats": self.training_stats
            }, f)
        print(f"Saved ML model to {self.model_path}")

    def extract_car_features(self, car_state: Dict, car_id: int,
                             call_floor: int, call_direction: str) -> Dict:
        """Extract features for a single car."""
        floor = car_state.get("floor") or 0
        motion = car_state.get("motion") or "stopped"
        direction = car_state.get("direction")
        svc_dir = car_state.get("service_direction")
        selections = car_state.get("selections") or []
        is_parking = car_state.get("is_parking", False)
        stop_reason = car_state.get("stop_reason")

        # Distance and direction to call
        distance = abs(floor - call_floor)
        floor_diff = call_floor - floor  # Positive = call above car

        # Is car moving toward call?
        moving_toward = False
        if direction == "up" and call_floor > floor:
            moving_toward = True
        elif direction == "down" and call_floor < floor:
            moving_toward = True

        # Service direction match
        svc_matches = (svc_dir == call_direction) if svc_dir not in (None, "none") else False
        svc_opposite = (svc_dir != call_direction and svc_dir not in (None, "none"))

        # At call floor?
        at_call_floor = (floor == call_floor)

        # Stop reason analysis
        stop_for_hall_call = bool(stop_reason and stop_reason.get("type") == "hall_call")
        stop_for_selection = bool(stop_reason and stop_reason.get("type") == "selection")
        stop_dir_matches = bool(stop_reason and stop_reason.get("direction") == call_direction)

        # Selections analysis
        n_selections = len(selections)
        has_selection_ahead = False
        has_selection_at_call = call_floor in selections
        if selections:
            if call_direction == "up":
                has_selection_ahead = any(s > floor for s in selections)
            else:
                has_selection_ahead = any(s < floor for s in selections)

        return {
            f"car{car_id}_floor": floor,
            f"car{car_id}_motion": MOTION_MAP.get(motion, 0),
            f"car{car_id}_direction": DIRECTION_MAP.get(direction, 0),
            f"car{car_id}_svc_dir": SVC_DIR_MAP.get(svc_dir, 0),
            f"car{car_id}_n_selections": n_selections,
            f"car{car_id}_is_parking": int(is_parking),
            f"car{car_id}_distance": distance,
            f"car{car_id}_floor_diff": floor_diff,
            f"car{car_id}_moving_toward": int(moving_toward),
            f"car{car_id}_svc_matches": int(svc_matches),
            f"car{car_id}_svc_opposite": int(svc_opposite),
            f"car{car_id}_at_call_floor": int(at_call_floor),
            f"car{car_id}_stop_for_hc": int(stop_for_hall_call),
            f"car{car_id}_stop_for_sel": int(stop_for_selection),
            f"car{car_id}_stop_dir_matches": int(stop_dir_matches),
            f"car{car_id}_sel_ahead": int(has_selection_ahead),
            f"car{car_id}_sel_at_call": int(has_selection_at_call),
        }

    def extract_features(self, snapshot: Dict, call_floor: int,
                        call_direction: str, call_age: float,
                        other_hall_calls: Dict, bank: int,
                        timestamp: Optional[float] = None) -> Dict:
        """Extract all features for a prediction."""
        features = {}

        # Call features
        features["call_floor"] = call_floor
        features["call_direction"] = DIRECTION_MAP.get(call_direction, 0)
        features["call_age"] = call_age

        # Other hall calls
        other_up = other_hall_calls.get("up", [])
        other_down = other_hall_calls.get("down", [])
        features["n_other_up"] = len(other_up)
        features["n_other_down"] = len(other_down)
        features["has_competing_call"] = int(
            (call_direction == "up" and call_floor in other_down) or
            (call_direction == "down" and call_floor in other_up)
        )

        # Time features (if timestamp available)
        if timestamp:
            dt = datetime.fromtimestamp(timestamp)
            features["hour"] = dt.hour
            features["minute"] = dt.minute
            features["day_of_week"] = dt.weekday()
            features["is_rush_hour"] = int(dt.hour in (7, 8, 9, 17, 18))
        else:
            features["hour"] = 12
            features["minute"] = 0
            features["day_of_week"] = 0
            features["is_rush_hour"] = 0

        # Car features (Bank 1: cars 1,2,3; Bank 2: car 4)
        if bank == 1:
            car_ids = [1, 2, 3]
        else:
            car_ids = [4]

        for car_id in car_ids:
            car_key = str(car_id)
            if car_key in snapshot:
                car_features = self.extract_car_features(
                    snapshot[car_key], car_id, call_floor, call_direction
                )
                features.update(car_features)
            else:
                # Car not in snapshot - fill with defaults
                for suffix in ["floor", "motion", "direction", "svc_dir",
                              "n_selections", "is_parking", "distance", "floor_diff",
                              "moving_toward", "svc_matches", "svc_opposite",
                              "at_call_floor", "stop_for_hc", "stop_for_sel",
                              "stop_dir_matches", "sel_ahead", "sel_at_call"]:
                    features[f"car{car_id}_{suffix}"] = 0

        return features

    def load_training_data(self, jsonl_path: str) -> Tuple[List[Dict], List[int]]:
        """Load and parse training data from JSONL file."""
        X_records = []
        y_labels = []

        with open(jsonl_path, "r") as f:
            for line in f:
                if not line.strip():
                    continue

                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue

                bank = record.get("bank", 1)
                call_floor = record.get("floor")
                call_direction = record.get("direction")
                other_hall_calls = record.get("other_hall_calls", {"up": [], "down": []})
                timestamp = record.get("timestamp")
                outcome = record.get("outcome", {})
                serving_car = outcome.get("serving_car")

                if not all([call_floor, call_direction, serving_car]):
                    continue

                # Skip Bank 2 (trivial - only one car)
                if bank == 2:
                    continue

                snapshots = record.get("snapshots", {})

                # Use snapshot at time 0 (initial state when call registered)
                # Could also train on multiple windows for more data
                if "0" in snapshots:
                    features = self.extract_features(
                        snapshots["0"], call_floor, call_direction,
                        call_age=0, other_hall_calls=other_hall_calls,
                        bank=bank, timestamp=timestamp
                    )
                    X_records.append(features)
                    y_labels.append(serving_car)

                # Also add snapshot at ~5 seconds for "mid-prediction" training
                for t in ["4", "5", "6"]:
                    if t in snapshots:
                        features = self.extract_features(
                            snapshots[t], call_floor, call_direction,
                            call_age=int(t), other_hall_calls=other_hall_calls,
                            bank=bank, timestamp=timestamp
                        )
                        X_records.append(features)
                        y_labels.append(serving_car)
                        break

        return X_records, y_labels

    def train(self, jsonl_path: str = "/data/predictor/training_data.jsonl",
              test_split: float = 0.2) -> Dict:
        """Train the model on historical data."""
        if not HAS_LIGHTGBM:
            return {"error": "LightGBM not available"}

        print(f"Loading training data from {jsonl_path}...")
        X_records, y_labels = self.load_training_data(jsonl_path)

        if len(X_records) < 10:
            return {"error": f"Not enough training data ({len(X_records)} samples)"}

        print(f"Loaded {len(X_records)} training samples")

        # Convert to numpy arrays
        self.feature_names = sorted(X_records[0].keys())
        X = np.array([[r.get(f, 0) for f in self.feature_names] for r in X_records])
        y = np.array(y_labels)

        # Train/test split
        n_test = max(1, int(len(X) * test_split))
        indices = np.random.permutation(len(X))
        train_idx, test_idx = indices[n_test:], indices[:n_test]

        X_train, X_test = X[train_idx], X[test_idx]
        y_train, y_test = y[train_idx], y[test_idx]

        print(f"Training on {len(X_train)} samples, testing on {len(X_test)} samples")

        # Create LightGBM datasets
        train_data = lgb.Dataset(X_train, label=y_train, feature_name=self.feature_names)
        test_data = lgb.Dataset(X_test, label=y_test, reference=train_data)

        # Training parameters
        params = {
            "objective": "multiclass",
            "num_class": 4,  # Cars 1, 2, 3 (0 unused)
            "metric": "multi_logloss",
            "boosting_type": "gbdt",
            "num_leaves": 15,
            "learning_rate": 0.1,
            "feature_fraction": 0.8,
            "bagging_fraction": 0.8,
            "bagging_freq": 5,
            "verbose": -1,
            "min_data_in_leaf": 3,
            "max_depth": 5,
        }

        # Train
        print("Training LightGBM model...")
        self.model = lgb.train(
            params,
            train_data,
            num_boost_round=100,
            valid_sets=[test_data],
            callbacks=[lgb.early_stopping(10, verbose=False)]
        )

        # Evaluate
        y_pred_proba = self.model.predict(X_test)
        y_pred = np.argmax(y_pred_proba, axis=1)
        accuracy = np.mean(y_pred == y_test)

        # Feature importance
        importance = dict(zip(self.feature_names, self.model.feature_importance()))
        top_features = sorted(importance.items(), key=lambda x: -x[1])[:10]

        self.training_stats = {
            "n_samples": len(X_records),
            "n_train": len(X_train),
            "n_test": len(X_test),
            "accuracy": accuracy,
            "top_features": top_features,
            "trained_at": datetime.now().isoformat()
        }

        # Save model
        self.save_model()

        print(f"\nTraining complete!")
        print(f"  Test accuracy: {accuracy:.1%}")
        print(f"  Top features:")
        for feat, imp in top_features[:5]:
            print(f"    {feat}: {imp}")

        return self.training_stats

    def predict(self, snapshot: Dict, call_floor: int, call_direction: str,
                call_age: float, other_hall_calls: Dict, bank: int,
                timestamp: Optional[float] = None) -> Optional[Tuple[int, float]]:
        """
        Predict which car will serve the call.

        Returns (predicted_car, confidence) or None if model not available.
        """
        if self.model is None or not HAS_LIGHTGBM:
            return None

        # Bank 2 is trivial (only car 4)
        if bank == 2:
            return (4, 1.0)

        features = self.extract_features(
            snapshot, call_floor, call_direction,
            call_age, other_hall_calls, bank, timestamp
        )

        # Convert to array in correct feature order
        X = np.array([[features.get(f, 0) for f in self.feature_names]])

        # Predict probabilities
        proba = self.model.predict(X)[0]  # Shape: (num_class,)

        # Get best car (indices 1, 2, 3 for Bank 1)
        # proba[0] is unused, proba[1] = car 1, etc.
        best_car = np.argmax(proba[1:4]) + 1
        confidence = proba[best_car]

        return (best_car, confidence)

    def predict_all_cars(self, snapshot: Dict, call_floor: int, call_direction: str,
                         call_age: float, other_hall_calls: Dict, bank: int,
                         timestamp: Optional[float] = None) -> Dict[int, float]:
        """
        Get prediction probabilities for all cars.

        Returns {car_id: probability} dict.
        """
        if self.model is None or not HAS_LIGHTGBM:
            return {}

        if bank == 2:
            return {4: 1.0}

        features = self.extract_features(
            snapshot, call_floor, call_direction,
            call_age, other_hall_calls, bank, timestamp
        )

        X = np.array([[features.get(f, 0) for f in self.feature_names]])
        proba = self.model.predict(X)[0]

        return {1: proba[1], 2: proba[2], 3: proba[3]}


def main():
    """Train the ML model."""
    import argparse

    parser = argparse.ArgumentParser(description="Train ML dispatch predictor")
    parser.add_argument("--data", default="/data/predictor/training_data.jsonl",
                       help="Path to training data JSONL")
    parser.add_argument("--model", default="/data/predictor/ml_model.pkl",
                       help="Path to save model")
    parser.add_argument("--test-split", type=float, default=0.2,
                       help="Fraction of data for testing")
    args = parser.parse_args()

    predictor = MLPredictor(model_path=args.model)
    stats = predictor.train(jsonl_path=args.data, test_split=args.test_split)

    if "error" in stats:
        print(f"Training failed: {stats['error']}")
        return 1

    print(f"\nModel saved to {args.model}")
    return 0


if __name__ == "__main__":
    exit(main())
