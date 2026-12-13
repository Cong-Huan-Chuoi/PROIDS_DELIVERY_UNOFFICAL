"""
M1/source.py

PRO-IDS M1 - Flow input sources.

Supported sources:
    1. CSV
    2. Live CICFlowMeter NDJSON via stdin
    3. Synthetic flows

Live NDJSON metadata:
    src_port
    dst_port
    protocol

Metadata is preserved separately from the canonical
77 model features.
"""

from __future__ import annotations

import csv
import json
import math
import sys

from pathlib import Path
from typing import Iterator

import numpy as np

from .schema import FEATURE_COLUMNS, FEATURE_DIM
from .preprocessor import FeaturePreprocessor


# ============================================================
# CSV FLOW SOURCE
# ============================================================

class CsvFlowSource:

    def __init__(
        self,
        path: str | Path,
        encoding: str = "latin-1"
    ):

        self.path = Path(path).expanduser().resolve()
        self.encoding = encoding

        if not self.path.is_file():
            raise FileNotFoundError(
                f"M1 input CSV not found: {self.path}"
            )

        # Inspect the CSV header only.
        # Data rows are streamed later.

        with self.path.open(
            "r",
            encoding=self.encoding,
            newline=""
        ) as stream:

            reader = csv.DictReader(stream)

            self.fieldnames = reader.fieldnames

            if not self.fieldnames:
                raise ValueError(
                    f"CSV has no header: {self.path}"
                )

            self.header_lookup = (
                FeaturePreprocessor.make_header_lookup(
                    self.fieldnames
                )
            )

    def iter_rows(
        self
    ) -> Iterator[tuple[int, dict[str, str | None]]]:

        with self.path.open(
            "r",
            encoding=self.encoding,
            newline=""
        ) as stream:

            reader = csv.DictReader(stream)

            for index, row in enumerate(reader):
                yield index, row


# ============================================================
# LIVE STDIN NDJSON FLOW SOURCE
# ============================================================

class StdinFlowSource:
    """
    Read raw flow features directly from CICFlowMeter stdout.

    Supported NDJSON formats:

    Legacy:
        {
            "features": [...]
        }

    Metadata-aware:
        {
            "src_port": 49179,
            "dst_port": 53,
            "protocol": 17,
            "features": [...]
        }

    The canonical feature vector remains exactly 77-dimensional.

    Source and destination ports are additional row metadata,
    not model features.

    Protocol metadata is validated against the canonical
    Protocol feature to avoid duplicate protocol columns.
    """

    METADATA_FIELDS = (
        "src_port",
        "dst_port",
        "protocol",
    )

    def __init__(self):

        self.fieldnames = [
            *FEATURE_COLUMNS,
            "src_port",
            "dst_port",
        ]

        self.header_lookup = (
            FeaturePreprocessor.make_header_lookup(
                self.fieldnames
            )
        )

        self.protocol_feature_index = (
            list(FEATURE_COLUMNS).index("Protocol")
        )

    # ========================================================
    # FEATURE VALIDATION
    # ========================================================

    @staticmethod
    def _validate_features(
        features: object
    ) -> list[int | float]:

        if not isinstance(features, list):
            raise ValueError(
                "features must be a JSON array"
            )

        if len(features) != FEATURE_DIM:
            raise ValueError(
                f"expected {FEATURE_DIM} features, "
                f"received {len(features)}"
            )

        for index, value in enumerate(features):

            if type(value) not in (int, float):
                raise ValueError(
                    f"feature {index} is not numeric"
                )

            if not math.isfinite(value):
                raise ValueError(
                    f"feature {index} is not finite"
                )

        return features

    # ========================================================
    # PORT VALIDATION
    # ========================================================

    @staticmethod
    def _validate_port(
        value: object,
        field_name: str
    ) -> int:

        if type(value) is not int:
            raise ValueError(
                f"{field_name} must be an integer"
            )

        if not 0 <= value <= 65535:
            raise ValueError(
                f"{field_name} outside valid port range"
            )

        return value

    # ========================================================
    # METADATA VALIDATION
    # ========================================================

    def _extract_metadata(
        self,
        record: dict,
        features: list[int | float]
    ) -> dict[str, int | None]:

        present = {
            name
            for name in self.METADATA_FIELDS
            if name in record
        }

        # Legacy NDJSON remains supported.

        if not present:

            return {
                "src_port": None,
                "dst_port": None,
            }

        # Metadata-aware records must provide all three fields.

        required = set(self.METADATA_FIELDS)

        if present != required:

            missing = required - present

            raise ValueError(
                f"incomplete flow metadata: "
                f"missing {sorted(missing)}"
            )

        src_port = self._validate_port(
            record["src_port"],
            "src_port"
        )

        dst_port = self._validate_port(
            record["dst_port"],
            "dst_port"
        )

        protocol = record["protocol"]

        if type(protocol) is not int:
            raise ValueError(
                "protocol metadata must be an integer"
            )

        if protocol not in (6, 17):
            raise ValueError(
                f"unsupported live protocol: {protocol}"
            )

        feature_protocol = features[
            self.protocol_feature_index
        ]

        if feature_protocol != protocol:
            raise ValueError(
                "protocol metadata does not match "
                "canonical Protocol feature"
            )

        return {
            "src_port": src_port,
            "dst_port": dst_port,
        }

    # ========================================================
    # NDJSON STREAM
    # ========================================================

    def iter_rows(
        self
    ) -> Iterator[
        tuple[int, dict[str, int | float | None]]
    ]:

        for index, line in enumerate(sys.stdin):

            try:

                record = json.loads(line)

                if not isinstance(record, dict):
                    raise ValueError(
                        "NDJSON record must be an object"
                    )

                features = self._validate_features(
                    record["features"]
                )

                metadata = self._extract_metadata(
                    record,
                    features
                )

                # Preserve canonical model feature order.

                row = dict(
                    zip(FEATURE_COLUMNS, features)
                )

                # Append non-model metadata.

                row.update(metadata)

            except (
                KeyError,
                TypeError,
                ValueError,
                OverflowError
            ) as exc:

                raise ValueError(
                    f"Invalid stdin NDJSON "
                    f"at line {index + 1}: {exc}"
                ) from exc

            yield index, row


# ============================================================
# SYNTHETIC FLOW SOURCE
# ============================================================

class SyntheticFlowSource:
    """
    Generate deterministic random inputs.

    Plumbing tests only.
    Do not use synthetic results for IDS evaluation.
    """

    def __init__(
        self,
        n: int,
        seed: int = 42
    ):

        if n < 0:
            raise ValueError(
                "synthetic request count cannot be negative"
            )

        self.n = n
        self.seed = seed
        self.header_lookup = {}

    def iter_rows(
        self
    ) -> Iterator[tuple[int, dict[str, str]]]:

        rng = np.random.default_rng(self.seed)

        for index in range(self.n):

            x = rng.standard_normal(
                len(FEATURE_COLUMNS)
            ).astype(np.float32)

            row = {
                feature: repr(float(value))
                for feature, value in zip(
                    FEATURE_COLUMNS,
                    x
                )
            }

            row["Label"] = str(
                int(rng.integers(0, 2))
            )

            row["request_id"] = (
                f"synthetic_{index:06d}"
            )

            row["deadline_budget_ms"] = "12.0"

            yield index, row