
#!/usr/bin/env python3
"""
PRO-IDS EDGE FEATURE ADAPTER

Raw CICFlowMeter CSV
    -> canonical 77 features
    -> saved StandardScaler.transform()
    -> standardized M1 request CSV

Does NOT fit a new scaler.
Does NOT quantize input features.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys

from pathlib import Path
from typing import Any, Mapping

import joblib
import numpy as np
import pandas as pd

from M1.schema import FEATURE_COLUMNS, normalize_column_name


# ============================================================
# 1. CONFIGURATION
# ============================================================

DEFAULT_SCALER = Path(
    Path(__file__).resolve().parents[2] / "PREPROCESSING" / "CICIDS2017v2_scaler.joblib"
)

PREPROCESSING_VERSION = (
    "cicids2017v2-77f-standardscaler-v1"
)

N_FEATURES = len(FEATURE_COLUMNS)


# ============================================================
# 2. EXCEPTIONS
# ============================================================

class InvalidFlowRecord(ValueError):
    """Flow cannot be represented by the trained 77-feature model."""


# ============================================================
# 3. EDGE FEATURE ADAPTER
# ============================================================

class EdgeFeatureAdapter:

    def __init__(
        self,
        scaler_path: str | Path = DEFAULT_SCALER
    ):

        self.scaler_path = Path(
            scaler_path
        ).expanduser().resolve()

        if not self.scaler_path.is_file():
            raise FileNotFoundError(
                f"Scaler not found: {self.scaler_path}"
            )

        # Load the ORIGINAL fitted scaler.
        self.scaler = joblib.load(
            self.scaler_path
        )

        if not callable(
            getattr(self.scaler, "transform", None)
        ):
            raise TypeError(
                "Loaded object does not provide transform()."
            )

        # ----------------------------------------------------
        # Validate scaler dimension
        # ----------------------------------------------------

        n_features = int(
            getattr(
                self.scaler,
                "n_features_in_",
                -1
            )
        )

        if n_features != N_FEATURES:
            raise ValueError(
                f"Scaler expects {n_features} features; "
                f"M1 schema expects {N_FEATURES}."
            )

        # ----------------------------------------------------
        # Validate exact feature order
        # ----------------------------------------------------

        scaler_names = getattr(
            self.scaler,
            "feature_names_in_",
            None
        )

        if scaler_names is None:
            raise ValueError(
                "Scaler has no feature_names_in_. "
                "Cannot safely verify feature order."
            )

        scaler_names = tuple(
            str(name) for name in scaler_names
        )

        if scaler_names != tuple(FEATURE_COLUMNS):

            mismatch = next(
                (
                    (i, expected, actual)
                    for i, (expected, actual) in enumerate(
                        zip(FEATURE_COLUMNS, scaler_names)
                    )
                    if expected != actual
                ),
                None
            )

            raise ValueError(
                "Scaler feature order differs from M1 schema. "
                f"First mismatch: {mismatch}"
            )

    # ========================================================
    # 3.1. BUILD COLUMN LOOKUP
    # ========================================================

    @staticmethod
    def make_lookup(
        fieldnames: list[str]
    ) -> dict[str, str]:

        lookup = {}

        for original in fieldnames:

            normalized = normalize_column_name(
                original
            )

            if normalized in lookup:
                raise ValueError(
                    f"Duplicate input column: {original!r}"
                )

            lookup[normalized] = original

        return lookup

    # ========================================================
    # 3.2. EXTRACT RAW 77 FEATURES
    # ========================================================

    @staticmethod
    def extract_raw_vector(
        row: Mapping[str, Any],
        lookup: Mapping[str, str]
    ) -> np.ndarray:

        values = []
        invalid = []

        for feature_name in FEATURE_COLUMNS:

            original_name = lookup.get(
                normalize_column_name(feature_name)
            )

            if original_name is None:
                raise InvalidFlowRecord(
                    f"Missing feature: {feature_name}"
                )

            raw = row.get(original_name)

            try:
                value = float(
                    str(raw).strip()
                )
            except (TypeError, ValueError):
                invalid.append(feature_name)
                continue

            if not math.isfinite(value):
                invalid.append(feature_name)
                continue

            values.append(value)

        if invalid:
            raise InvalidFlowRecord(
                "Invalid feature values: "
                + ", ".join(invalid[:8])
            )

        vector = np.asarray(
            values,
            dtype=np.float64
        )

        if vector.shape != (N_FEATURES,):
            raise InvalidFlowRecord(
                f"Expected {N_FEATURES} features; "
                f"received {vector.shape}."
            )

        return vector

    # ========================================================
    # 3.3. STANDARD SCALING
    # ========================================================

    def transform_batch(
        self,
        raw_batch: np.ndarray
    ) -> np.ndarray:

        X = np.asarray(
            raw_batch,
            dtype=np.float64
        )

        if X.ndim != 2 or X.shape[1] != N_FEATURES:
            raise ValueError(
                f"Expected (N, {N_FEATURES}), got {X.shape}."
            )

        if not np.isfinite(X).all():
            raise ValueError(
                "Raw batch contains NaN/Inf."
            )

        # Preserve the feature names used during scaler fitting.
        frame = pd.DataFrame(
            X,
            columns=list(FEATURE_COLUMNS)
        )

        # IMPORTANT:
        # Transform only. Never fit or fit_transform here.
        scaled = self.scaler.transform(frame)

        scaled = np.asarray(
            scaled,
            dtype=np.float32
        )

        if scaled.shape != X.shape:
            raise ValueError(
                f"Scaler returned unexpected shape: {scaled.shape}"
            )

        if not np.isfinite(scaled).all():
            raise ValueError(
                "Scaler returned NaN/Inf."
            )

        return scaled

    # ========================================================
    # 3.4. SINGLE FLOW API
    # ========================================================

    def transform_mapping(
        self,
        raw_record: Mapping[str, Any]
    ) -> dict[str, float]:

        lookup = self.make_lookup(
            list(raw_record.keys())
        )

        raw = self.extract_raw_vector(
            raw_record,
            lookup
        )

        scaled = self.transform_batch(
            raw.reshape(1, -1)
        )[0]

        return {
            name: float(value)
            for name, value in zip(
                FEATURE_COLUMNS,
                scaled
            )
        }


# ============================================================
# 4. REQUEST METADATA
# ============================================================

def validate_deadline(
    value: Any,
    fallback: float
) -> float:

    if value is None or str(value).strip() == "":
        return fallback

    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        raise InvalidFlowRecord(
            f"Invalid deadline: {value!r}"
        ) from None

    if not math.isfinite(result) or result <= 0:
        raise InvalidFlowRecord(
            f"Deadline must be finite and positive: {value!r}"
        )

    return result


# ============================================================
# 5. CSV ADAPTATION
# ============================================================

def adapt_csv(
    input_path: str | Path,
    output_path: str | Path,
    adapter: EdgeFeatureAdapter,
    *,
    deadline_ms: float = 12.0,
    batch_size: int = 2048,
    input_encoding: str = "utf-8-sig",
    invalid_policy: str = "drop",
    overwrite: bool = False
) -> dict[str, int]:

    source = Path(
        input_path
    ).expanduser().resolve()

    destination = Path(
        output_path
    ).expanduser().resolve()

    if not source.is_file():
        raise FileNotFoundError(
            f"Input CSV not found: {source}"
        )

    if source == destination:
        raise ValueError(
            "Input and output must be different."
        )

    if not math.isfinite(deadline_ms) or deadline_ms <= 0:
        raise ValueError(
            "deadline_ms must be positive and finite."
        )

    if batch_size < 1:
        raise ValueError(
            "batch_size must be >= 1."
        )

    if invalid_policy not in {"drop", "error"}:
        raise ValueError(
            "invalid_policy must be drop or error."
        )

    rejected_path = destination.with_name(
        destination.name + ".rejected.csv"
    )

    if not overwrite and (
        destination.exists() or rejected_path.exists()
    ):
        raise FileExistsError(
            f"Output already exists: {destination}. "
            "Choose another path or pass --overwrite."
        )

    destination.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp_output = destination.with_name(
        destination.name + ".tmp"
    )

    temp_rejected = rejected_path.with_name(
        rejected_path.name + ".tmp"
    )

    temp_output.unlink(missing_ok=True)
    temp_rejected.unlink(missing_ok=True)

    total = 0
    accepted = 0
    rejected = 0

    pending = []
    rejection_samples = []

    try:

        with source.open(
            "r",
            encoding=input_encoding,
            newline=""
        ) as in_stream:

            reader = csv.DictReader(in_stream)

            if not reader.fieldnames:
                raise ValueError(
                    "Input CSV has no header."
                )

            lookup = adapter.make_lookup(
                reader.fieldnames
            )

            # ------------------------------------------------
            # Validate required columns
            # ------------------------------------------------

            missing = [
                name
                for name in FEATURE_COLUMNS
                if normalize_column_name(name) not in lookup
            ]

            if missing:
                raise ValueError(
                    "Input CSV missing features: "
                    + ", ".join(missing)
                )

            # Prevent accidental double scaling of this adapter's output.
            if "preprocessing_version" in lookup:
                raise ValueError(
                    "Input already has preprocessing_version. "
                    "Use the original raw flow CSV."
                )

            request_id_col = lookup.get("request_id")
            timestamp_col = lookup.get("timestamp")
            deadline_col = lookup.get("deadline_budget_ms")
            flow_id_col = lookup.get("flow id")

            label_candidates = [
                lookup[name]
                for name in ("label", "labels")
                if name in lookup
            ]

            if len(label_candidates) > 1:
                raise ValueError(
                    "Input contains both Label and Labels."
                )

            label_col = (
                label_candidates[0]
                if label_candidates else None
            )

            # ------------------------------------------------
            # M1-compatible output schema
            # ------------------------------------------------

            output_columns = [
                "request_id",
                "timestamp",
                "deadline_budget_ms",
                "preprocessing_version",
                *FEATURE_COLUMNS
            ]

            if label_col:
                output_columns.append("Label")

            with (
                temp_output.open(
                    "w", encoding="utf-8", newline=""
                ) as out_stream,
                temp_rejected.open(
                    "w", encoding="utf-8", newline=""
                ) as reject_stream
            ):

                writer = csv.DictWriter(
                    out_stream,
                    fieldnames=output_columns
                )

                writer.writeheader()

                reject_writer = csv.DictWriter(
                    reject_stream,
                    fieldnames=[
                        "source_row_index",
                        "flow_id",
                        "timestamp",
                        "reason"
                    ]
                )

                reject_writer.writeheader()

                # --------------------------------------------
                # Transform and write one batch
                # --------------------------------------------

                def flush_pending():

                    nonlocal accepted

                    if not pending:
                        return

                    raw_batch = np.vstack([
                        item[1] for item in pending
                    ])

                    scaled_batch = adapter.transform_batch(
                        raw_batch
                    )

                    for (metadata, _), scaled_vector in zip(
                        pending,
                        scaled_batch
                    ):

                        output_row = dict(metadata)

                        for name, value in zip(
                            FEATURE_COLUMNS,
                            scaled_vector
                        ):
                            output_row[name] = repr(
                                float(value)
                            )

                        writer.writerow(output_row)

                    accepted += len(pending)
                    pending.clear()

                # --------------------------------------------
                # Read input flow records
                # --------------------------------------------

                for row_index, row in enumerate(reader):

                    total += 1

                    try:

                        raw_vector = adapter.extract_raw_vector(
                            row,
                            lookup
                        )

                        raw_deadline = (
                            row.get(deadline_col)
                            if deadline_col else None
                        )

                        flow_deadline = validate_deadline(
                            raw_deadline,
                            deadline_ms
                        )

                        raw_id = (
                            row.get(request_id_col)
                            if request_id_col else None
                        )

                        request_id = (
                            str(raw_id).strip()
                            if raw_id is not None
                            and str(raw_id).strip()
                            else f"EDGE_{row_index + 1:012d}"
                        )

                        timestamp = (
                            str(row.get(timestamp_col) or "").strip()
                            if timestamp_col else ""
                        )

                        metadata = {
                            "request_id": request_id,
                            "timestamp": timestamp,
                            "deadline_budget_ms": repr(
                                float(flow_deadline)
                            ),
                            "preprocessing_version": (
                                PREPROCESSING_VERSION
                            )
                        }

                        if label_col:
                            metadata["Label"] = row.get(
                                label_col,
                                ""
                            )

                        pending.append(
                            (metadata, raw_vector)
                        )

                        if len(pending) >= batch_size:
                            flush_pending()

                    except InvalidFlowRecord as exc:

                        rejected += 1

                        reject_writer.writerow({
                            "source_row_index": row_index,
                            "flow_id": (
                                row.get(flow_id_col, "")
                                if flow_id_col else ""
                            ),
                            "timestamp": (
                                row.get(timestamp_col, "")
                                if timestamp_col else ""
                            ),
                            "reason": str(exc)
                        })

                        if len(rejection_samples) < 10:
                            rejection_samples.append(
                                f"row {row_index}: {exc}"
                            )

                        if invalid_policy == "error":
                            raise RuntimeError(
                                f"Invalid flow at row {row_index}."
                            ) from exc

                flush_pending()

        if accepted == 0:
            raise ValueError(
                "No valid flow rows were produced."
            )

        # Publish only after successful completion.
        os.replace(
            temp_output,
            destination
        )

        if rejected:
            os.replace(
                temp_rejected,
                rejected_path
            )
        else:
            temp_rejected.unlink(missing_ok=True)
            rejected_path.unlink(missing_ok=True)

    except Exception:
        temp_output.unlink(missing_ok=True)
        temp_rejected.unlink(missing_ok=True)
        raise

    if rejection_samples:
        print(
            "First rejected rows:",
            file=sys.stderr
        )

        for sample in rejection_samples:
            print(
                "  - " + sample,
                file=sys.stderr
            )

    return {
        "total_rows": total,
        "accepted_rows": accepted,
        "rejected_rows": rejected
    }


# ============================================================
# 6. CLI
# ============================================================

def build_parser():

    parser = argparse.ArgumentParser(
        description=(
            "Convert raw CICFlowMeter CSV "
            "to standardized PRO-IDS requests."
        )
    )

    parser.add_argument(
        "--input",
        help="Raw CICFlowMeter CSV"
    )

    parser.add_argument(
        "--output",
        help="M1-compatible output CSV"
    )

    parser.add_argument(
        "--scaler",
        default=str(DEFAULT_SCALER)
    )

    parser.add_argument(
        "--deadline-ms",
        type=float,
        default=12.0
    )

    parser.add_argument(
        "--batch-size",
        type=int,
        default=2048
    )

    parser.add_argument(
        "--input-encoding",
        default="utf-8-sig"
    )

    parser.add_argument(
        "--invalid-policy",
        choices=["drop", "error"],
        default="drop"
    )

    parser.add_argument(
        "--overwrite",
        action="store_true"
    )

    parser.add_argument(
        "--check-only",
        action="store_true"
    )

    return parser


def main():

    parser = build_parser()
    args = parser.parse_args()

    try:

        adapter = EdgeFeatureAdapter(
            args.scaler
        )

        print(f"Scaler OK      : {adapter.scaler_path}")
        print(f"Feature count  : {N_FEATURES}")
        print(f"Preprocessing  : {PREPROCESSING_VERSION}")

        if args.check_only:
            return 0

        if not args.input or not args.output:
            parser.error(
                "--input and --output are required."
            )

        stats = adapt_csv(
            args.input,
            args.output,
            adapter,
            deadline_ms=args.deadline_ms,
            batch_size=args.batch_size,
            input_encoding=args.input_encoding,
            invalid_policy=args.invalid_policy,
            overwrite=args.overwrite
        )

        print("\n========== ADAPTER SUMMARY ==========")
        print(f"Total rows    : {stats['total_rows']:,}")
        print(f"Accepted      : {stats['accepted_rows']:,}")
        print(f"Rejected      : {stats['rejected_rows']:,}")
        print(f"Output        : {Path(args.output).resolve()}")

        if stats["rejected_rows"]:
            print(
                f"Reject audit  : "
                f"{args.output}.rejected.csv"
            )

        return 0

    except Exception as exc:

        print(
            f"ERROR: {exc}",
            file=sys.stderr
        )

        return 2


if __name__ == "__main__":
    raise SystemExit(main())
