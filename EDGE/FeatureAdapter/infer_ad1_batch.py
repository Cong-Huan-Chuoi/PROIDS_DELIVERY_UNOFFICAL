"""
PRO-IDS AD1 batch inference.

Input:
    Adapted 77-feature CSV
    Flow metadata CSV

Processing:
    Load original StandardScaler
    Scale 77 features
    Run original AD1v2 MLPClassifier
    Save predictions and probabilities

No retraining.
No scaler fitting.
No threshold modification.
"""

import csv
import json
import warnings

from collections import Counter
from pathlib import Path

import joblib
import numpy as np
import sklearn

from schema import FEATURE_COLUMNS, METADATA_COLUMNS


HOME = Path.home()
BASE = HOME / "proids"

MODEL_PATH = BASE / "models/AD1v2_model.joblib"
SCALER_PATH = BASE / "models/CICIDS2017v2_scaler.joblib"

INPUT_DIR = BASE / "features/part001"

FEATURE_FILE = (
    INPUT_DIR /
    "Friday_part001_clean.pcap_ISCX_features77.csv"
)

METADATA_FILE = (
    INPUT_DIR /
    "Friday_part001_clean.pcap_ISCX_flow_metadata.csv"
)

OUTPUT_DIR = BASE / "predictions/part001"

PREDICTION_FILE = (
    OUTPUT_DIR /
    "Friday_part001_clean.pcap_ISCX_ad1_predictions.csv"
)

REPORT_FILE = (
    OUTPUT_DIR /
    "Friday_part001_clean.pcap_ISCX_ad1_report.json"
)


def load_feature_matrix(path):

    if not path.is_file():
        raise FileNotFoundError(path)

    values = []

    with open(path, "r", newline="", encoding="utf-8-sig") as f:

        reader = csv.reader(f)
        header = next(reader, None)

        if header != list(FEATURE_COLUMNS):
            raise ValueError(
                "Input feature schema does not match AD1 schema"
            )

        for line_number, row in enumerate(reader, start=2):

            if len(row) != 77:
                raise ValueError(
                    f"Invalid column count at line {line_number}"
                )

            try:
                numeric_row = [float(value) for value in row]
            except ValueError as error:
                raise ValueError(
                    f"Non-numeric input at line {line_number}"
                ) from error

            if not np.isfinite(numeric_row).all():
                raise ValueError(
                    f"NaN or Inf at line {line_number}"
                )

            values.append(numeric_row)

    if not values:
        raise ValueError("No feature records found")

    return np.asarray(values, dtype=np.float64)


def load_metadata(path):

    if not path.is_file():
        raise FileNotFoundError(path)

    with open(path, "r", newline="", encoding="utf-8-sig") as f:

        reader = csv.DictReader(f)

        expected_header = [
            "flow_index",
            *METADATA_COLUMNS
        ]

        if reader.fieldnames != expected_header:
            raise ValueError(
                "Metadata schema does not match expected schema"
            )

        metadata = list(reader)

    return metadata


def main():

    print("=" * 65)
    print("PRO-IDS AD1 INFERENCE")
    print("=" * 65)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    print("\n1. Loading feature matrix...")

    X = load_feature_matrix(FEATURE_FILE)
    metadata = load_metadata(METADATA_FILE)

    if len(X) != len(metadata):
        raise ValueError(
            f"Feature/metadata mismatch: {len(X)} vs {len(metadata)}"
        )

    for i, item in enumerate(metadata, start=1):
        if item["flow_index"] != str(i):
            raise ValueError(
                f"Invalid flow_index at metadata row {i}"
            )

    print("Feature matrix shape:", X.shape)
    print("Metadata records:", len(metadata))

    print("\n2. Loading original artifacts...")

    scaler = joblib.load(SCALER_PATH)
    model = joblib.load(MODEL_PATH)

    if scaler.n_features_in_ != 77:
        raise ValueError("Scaler feature count is not 77")

    if list(scaler.feature_names_in_) != list(FEATURE_COLUMNS):
        raise ValueError("Scaler feature order mismatch")

    if model.n_features_in_ != 77:
        raise ValueError("AD1 input dimension is not 77")

    classes = [int(value) for value in model.classes_]

    if set(classes) != {0, 1}:
        raise ValueError(
            f"Unexpected AD1 classes: {classes}"
        )

    print("Scaler features:", scaler.n_features_in_)
    print("AD1 features:", model.n_features_in_)
    print("AD1 classes:", classes)
    print("Scikit-learn:", sklearn.__version__)

    print("\n3. Scaling features...")

    # The scaler was fitted with named columns.
    # Its feature_names_in_ has already been checked against
    # the exact column order used to construct X.
    # Only suppress the expected warning for ndarray input.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="X does not have valid feature names",
            category=UserWarning
        )

        X_scaled = scaler.transform(X)

    if X_scaled.shape != (len(X), 77):
        raise ValueError(
            f"Unexpected scaled shape: {X_scaled.shape}"
        )

    if not np.isfinite(X_scaled).all():
        raise ValueError(
            "Scaled matrix contains NaN or Infinity"
        )

    print("Scaled matrix shape:", X_scaled.shape)
    print("Scaled values: finite")

    print("\n4. Running AD1 inference...")

    predictions = model.predict(X_scaled)
    probabilities = model.predict_proba(X_scaled)

    if probabilities.shape != (len(X), 2):
        raise ValueError(
            f"Unexpected probability shape: {probabilities.shape}"
        )

    class_to_index = {
        class_value: index
        for index, class_value in enumerate(classes)
    }

    benign_index = class_to_index[0]
    attack_index = class_to_index[1]

    benign_probs = probabilities[:, benign_index]
    attack_probs = probabilities[:, attack_index]

    counts = Counter(int(value) for value in predictions)

    if sum(counts.values()) != len(X):
        raise ValueError("Prediction count mismatch")

    print("Predictions:", len(predictions))

    print("\n5. Saving prediction results...")

    output_header = [
        "flow_index",
        *METADATA_COLUMNS,
        "predicted_label",
        "predicted_class",
        "probability_benign",
        "probability_attack"
    ]

    with open(
        PREDICTION_FILE,
        "w",
        newline="",
        encoding="utf-8"
    ) as f:

        writer = csv.writer(f)
        writer.writerow(output_header)

        for i, (prediction, meta) in enumerate(
            zip(predictions, metadata)
        ):

            predicted_label = int(prediction)

            predicted_class = (
                "BENIGN" if predicted_label == 0
                else "ATTACK"
            )

            writer.writerow([
                i + 1,
                *[meta[name] for name in METADATA_COLUMNS],
                predicted_label,
                predicted_class,
                f"{benign_probs[i]:.10f}",
                f"{attack_probs[i]:.10f}"
            ])

    report = {
        "status": "PASS",
        "input_records": len(X),
        "feature_count": 77,
        "model_classes": classes,
        "sklearn_version": sklearn.__version__,
        "prediction_distribution": {
            "0_BENIGN": counts.get(0, 0),
            "1_ATTACK": counts.get(1, 0)
        },
        "mean_probability_benign": float(
            np.mean(benign_probs)
        ),
        "mean_probability_attack": float(
            np.mean(attack_probs)
        ),
        "prediction_file": str(PREDICTION_FILE),
        "ground_truth_available": False
    }

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=4, ensure_ascii=False)

    print("\n" + "=" * 65)
    print("AD1 INFERENCE REPORT")
    print("=" * 65)

    print("Status:", report["status"])
    print("Input flows:", len(X))
    print("Feature count:", 77)
    print("Benign predictions:", counts.get(0, 0))
    print("Attack predictions:", counts.get(1, 0))

    print(
        "Mean benign probability:",
        f"{np.mean(benign_probs):.6f}"
    )

    print(
        "Mean attack probability:",
        f"{np.mean(attack_probs):.6f}"
    )

    print("\nPrediction file:", PREDICTION_FILE)
    print("Report file:", REPORT_FILE)

    print("=" * 65)


if __name__ == "__main__":
    main()
