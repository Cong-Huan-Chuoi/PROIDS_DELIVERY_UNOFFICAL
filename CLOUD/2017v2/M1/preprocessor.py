"""
M1/preprocessor.py

PRO-IDS - Feature validation and standardization.

Supported input representations:
    raw:
        CICFlowMeter features.
        Apply the pretrained StandardScaler.

    scaled:
        Windows CSV benchmark.
        Features have already been standardized.
        Do not apply the scaler again.
"""

from __future__ import annotations

import math

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import joblib
import numpy as np
import pandas as pd

from sklearn.preprocessing import StandardScaler
from sklearn.utils.validation import check_is_fitted

from .schema import (
    FEATURE_COLUMNS,
    normalize_column_name,
)


class InvalidRequestRow(ValueError):
    """Raised when a row cannot become a valid request."""


@dataclass(frozen=True, slots=True)
class PreprocessorConfig:

    invalid_row_policy: str = "drop"

    binary_label_mode: str = "non_benign_is_attack"

    # WINDOWS / CSV BENCHMARK:
    # Preserve compatibility with the original M1.
    input_representation: str = "scaled"

    # CICFLOWMETER / EDGE TESTBED:
    # Set input_representation to "raw" in YAML.
    scaler_path: str | Path | None = None


class FeaturePreprocessor:

    def __init__(
        self,
        config: PreprocessorConfig | None = None
    ):

        self.config = config or PreprocessorConfig()

        if self.config.invalid_row_policy not in {
            "drop", "zero"
        }:
            raise ValueError(
                "invalid_row_policy must be drop or zero"
            )

        if (
            self.config.binary_label_mode
            != "non_benign_is_attack"
        ):
            raise ValueError(
                "Unsupported binary label mode"
            )

        self.input_representation = (
            self.config.input_representation
            .strip()
            .lower()
        )

        if self.input_representation not in {
            "raw", "scaled"
        }:
            raise ValueError(
                "input_representation must be raw or scaled"
            )

        self.scaler = None

        # ==================================================
        # CICFLOWMETER / EDGE TESTBED
        # ==================================================

        if self.input_representation == "raw":

            self.scaler = self._load_scaler(
                self.config.scaler_path
            )

        # ==================================================
        # WINDOWS / CSV BENCHMARK
        # ==================================================

        elif self.input_representation == "scaled":

            # Input has already been standardized.
            # Never apply StandardScaler twice.

            if self.config.scaler_path is not None:
                raise ValueError(
                    "scaled input must not specify a scaler"
                )

    # ======================================================
    # LOAD PRETRAINED SCALER
    # ======================================================

    @staticmethod
    def _load_scaler(
        scaler_path: str | Path | None
    ) -> StandardScaler:

        if scaler_path is None:
            raise ValueError(
                "scaler_path is required for raw input"
            )

        path = (
            Path(scaler_path)
            .expanduser()
            .resolve()
        )

        if not path.is_file():
            raise FileNotFoundError(
                f"Scaler not found: {path}"
            )

        scaler = joblib.load(path)

        if not isinstance(scaler, StandardScaler):
            raise TypeError(
                "Expected a fitted StandardScaler"
            )

        check_is_fitted(scaler)

        expected_dim = len(FEATURE_COLUMNS)

        actual_dim = int(scaler.n_features_in_)

        if actual_dim != expected_dim:
            raise ValueError(
                f"Scaler feature dimension mismatch: "
                f"expected={expected_dim}, "
                f"actual={actual_dim}"
            )

        if not hasattr(scaler, "feature_names_in_"):
            raise ValueError(
                "Scaler does not contain feature_names_in_"
            )

        scaler_columns = list(
            scaler.feature_names_in_
        )

        if scaler_columns != list(FEATURE_COLUMNS):
            raise ValueError(
                "Scaler feature order does not match "
                "M1 FEATURE_COLUMNS"
            )

        return scaler

    # ======================================================
    # VALIDATE CSV HEADER
    # ======================================================

    @staticmethod
    def make_header_lookup(
        fieldnames: list[str] | None
    ) -> dict[str, str]:

        if not fieldnames:
            raise InvalidRequestRow(
                "CSV header is missing"
            )

        lookup = {}

        for original in fieldnames:

            normalized = normalize_column_name(
                original
            )

            if normalized in lookup:
                raise InvalidRequestRow(
                    f"Duplicate CSV header: {original!r}"
                )

            lookup[normalized] = original

        missing = [
            name
            for name in FEATURE_COLUMNS
            if normalize_column_name(name) not in lookup
        ]

        if missing:
            raise InvalidRequestRow(
                "CSV is missing required features: "
                + ", ".join(missing[:12])
            )

        return lookup

    # ======================================================
    # EXTRACT AND VALIDATE FEATURES
    # ======================================================

    def extract_features(
        self,
        row: Mapping[str, str | None],
        header_lookup: Mapping[str, str],
        *,
        apply_scaling: bool = True,
    ) -> np.ndarray:

        values = []
        invalid_features = []

        for feature_name in FEATURE_COLUMNS:

            original_column = header_lookup[
                normalize_column_name(feature_name)
            ]

            raw = row.get(original_column)

            try:

                value = float(str(raw).strip())

                if not math.isfinite(value):
                    raise ValueError("non-finite")

            except (TypeError, ValueError):

                invalid_features.append(
                    feature_name
                )

                if self.config.invalid_row_policy == "zero":
                    value = 0.0
                else:
                    continue

            values.append(value)

        if (
            invalid_features
            and self.config.invalid_row_policy == "drop"
        ):
            raise InvalidRequestRow(
                "Invalid feature(s): "
                + ", ".join(invalid_features[:8])
            )

        # Preserve float64 precision before standardization.
        vector = np.asarray(
            values,
            dtype=np.float64
        )

        if (
            vector.shape != (len(FEATURE_COLUMNS),)
            or not np.isfinite(vector).all()
        ):
            raise InvalidRequestRow(
                "Invalid feature vector shape or values"
            )


        if apply_scaling:
            return self.standardize_features(vector)
        return vector

    # ======================================================
    # STANDARDIZATION
    # ======================================================

    def standardize_features(
        self,
        vector: np.ndarray
    ) -> np.ndarray:

        # --------------------------------------------------
        # CICFLOWMETER / EDGE TESTBED
        # --------------------------------------------------

        if self.input_representation == "raw":

            # Preserve the exact feature names and order
            # used when fitting the original scaler.

            frame = pd.DataFrame(
                vector.reshape(1, -1),
                columns=list(FEATURE_COLUMNS)
            )

            transformed = self.scaler.transform(
                frame
            )

            output = np.asarray(
                transformed,
                dtype=np.float32
            ).reshape(-1)

        # --------------------------------------------------
        # WINDOWS / CSV BENCHMARK
        # --------------------------------------------------

        else:

            # Already standardized by Preprocessing2.py.
            # Only convert to the canonical dtype.

            output = np.asarray(
                vector,
                dtype=np.float32
            ).reshape(-1)

        if output.shape != (len(FEATURE_COLUMNS),):
            raise InvalidRequestRow(
                "Invalid standardized feature dimension"
            )

        if not np.isfinite(output).all():
            raise InvalidRequestRow(
                "Standardized vector contains NaN or Inf"
            )

        return output

    # ======================================================
    # BINARY LABEL PREPROCESSING
    # ======================================================

    @staticmethod
    def extract_label(
        row: Mapping[str, str | None],
        header_lookup: Mapping[str, str],
        label_column: str | None = "auto"
    ) -> int | None:

        if label_column is None:
            return None

        if label_column == "auto":

            candidates = (
                "label",
                "labels"
            )

            original = next(
                (
                    header_lookup[c]
                    for c in candidates
                    if c in header_lookup
                ),
                None
            )

        else:

            original = header_lookup.get(
                normalize_column_name(label_column)
            )

        if original is None:
            return None

        raw = row.get(original)

        text = (
            ""
            if raw is None
            else str(raw).strip()
        )

        if not text:
            return None

        try:
            numeric = float(text)
        except ValueError:
            numeric = None

        if numeric is not None:

            if numeric in (0.0, 1.0):
                return int(numeric)

            raise InvalidRequestRow(
                f"Binary label must be 0/1, got {text!r}"
            )

        normalized = (
            text.casefold()
            .replace("_", " ")
            .replace("-", " ")
        )

        benign_values = {
            "benign",
            "benigntraffic",
            "benign traffic",
            "normal"
        }

        if normalized in benign_values:
            return 0

        return 1