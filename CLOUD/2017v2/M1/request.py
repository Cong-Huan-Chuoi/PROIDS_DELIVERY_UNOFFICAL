"""
M1/request.py

Canonical request object shared by PRO-IDS modules.

Deadline semantics
------------------
t0_mono is the Edge-local monotonic timestamp at which the 77-feature
vector becomes available to the inference pipeline.

The deadline starts at this point.

Queueing, predictor execution, policy execution, dispatch,
network transfer, Cloud queueing/inference, and returning
the response are inside the deadline.

Payload semantics
----------------
The Cloud request body is compact UTF-8 JSON containing:
    - request_id
    - preprocessing_version
    - remaining_deadline_ms
    - x (the 77 feature values)

remaining_deadline_ms is serialized as a zero-padded fixed-width
decimal string. This keeps application-body length constant as
the deadline counts down.

Cloud should parse this field using:

    float(payload["remaining_deadline_ms"])

The size counts the application body only. HTTP/TCP/IP/TLS
headers are not included.

M5 must send to_m5_bytes() directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import json
import math
import time

import numpy as np

from .schema import FEATURE_COLUMNS


# Width = 12 integer digits + decimal point + 3 fractional digits.
# Maximum supported deadline: 999,999,999,999.999 ms.
REMAINING_DEADLINE_WIDTH = 16
REMAINING_DEADLINE_DECIMALS = 3


@dataclass(frozen=True, slots=True)
class FlowRequest:
    """
    One prepared flow request emitted by M1.
    """

    request_id: str

    x: np.ndarray = field(
        repr=False,
        compare=False
    )

    deadline_budget_ms: float

    t0_mono: float

    deadline_at_mono: float

    # Optional for compatibility with older call sites.
    # The value is always recalculated from the actual payload.
    request_size_bytes: int | float | None = None

    true_label: int | None = None

    source_row_index: int = -1

    source_timestamp: str | None = None

    scheduled_arrival_s: float = 0.0

    source_cycle: int = 0

    is_synthetic: bool = False

    preprocessing_version: str = "cicids2017v2-77f-input-as-provided-v1"

    metadata: dict[str, Any] = field(
        default_factory=dict,
        compare=False
    )

    def __post_init__(self) -> None:

        if not str(self.request_id).strip():
            raise ValueError(
                "request_id cannot be empty"
            )

        # ------------------------------------------------
        # 1. Validate feature vector
        # ------------------------------------------------

        vector = np.asarray(
            self.x,
            dtype=np.float32
        ).reshape(-1).copy()

        if vector.size != len(FEATURE_COLUMNS):
            raise ValueError(
                f"Expected {len(FEATURE_COLUMNS)} features, "
                f"got {vector.size}"
            )

        if not np.isfinite(vector).all():
            raise ValueError(
                "Feature vector contains NaN or Inf"
            )

        # ------------------------------------------------
        # 2. Validate preprocessing version
        # ------------------------------------------------

        version = str(
            self.preprocessing_version
        ).strip()

        if not version:
            raise ValueError(
                "preprocessing_version cannot be empty"
            )

        # ------------------------------------------------
        # 3. Validate numeric metadata
        # ------------------------------------------------

        numeric_values = {
            "deadline_budget_ms": self.deadline_budget_ms,
            "t0_mono": self.t0_mono,
            "deadline_at_mono": self.deadline_at_mono,
            "scheduled_arrival_s": self.scheduled_arrival_s,
        }

        for name, value in numeric_values.items():

            try:
                finite = math.isfinite(float(value))

            except (TypeError, ValueError):
                finite = False

            if not finite:
                raise ValueError(
                    f"{name} must be a finite number"
                )

        if float(self.deadline_budget_ms) <= 0:
            raise ValueError(
                "deadline_budget_ms must be > 0"
            )

        if float(self.scheduled_arrival_s) < 0:
            raise ValueError(
                "scheduled_arrival_s must be >= 0"
            )

        if self.source_cycle < 0:
            raise ValueError(
                "source_cycle must be >= 0"
            )

        if self.true_label not in (None, 0, 1):
            raise ValueError(
                "true_label must be None, 0 or 1"
            )

        # ------------------------------------------------
        # 4. Validate absolute deadline
        # ------------------------------------------------

        expected_deadline = (
            float(self.t0_mono)
            + float(self.deadline_budget_ms) / 1000.0
        )

        if not math.isclose(
            float(self.deadline_at_mono),
            expected_deadline,
            rel_tol=1e-7,
            abs_tol=1e-7
        ):
            raise ValueError(
                "deadline_at_mono is inconsistent with "
                "t0_mono and deadline_budget_ms"
            )

        # ------------------------------------------------
        # 5. Make request immutable
        # ------------------------------------------------

        vector.setflags(write=False)

        object.__setattr__(
            self,
            "x",
            vector
        )

        object.__setattr__(
            self,
            "request_id",
            str(self.request_id).strip()
        )

        object.__setattr__(
            self,
            "preprocessing_version",
            version
        )

        object.__setattr__(
            self,
            "metadata",
            dict(self.metadata)
        )

        # ------------------------------------------------
        # 6. Calculate actual payload size
        # ------------------------------------------------

        # The remaining-deadline field has a fixed width.
        # Therefore, its changing value does not change
        # the number of bytes in the request body.

        canonical_size = len(
            self._encode_payload(
                remaining_deadline_ms=0.0
            )
        )

        object.__setattr__(
            self,
            "request_size_bytes",
            canonical_size
        )

    # ====================================================
    # FEATURE ACCESS
    # ====================================================

    @property
    def feature_dict(self) -> dict[str, float]:
        """
        Return the 77 features using canonical column names.
        """

        return {
            name: float(self.x[index])
            for index, name in enumerate(FEATURE_COLUMNS)
        }

    # ====================================================
    # DEADLINE ACCESS
    # ====================================================

    @property
    def deadline_ms(self) -> float:
        """
        Original deadline budget D_i, in milliseconds.
        """

        return float(self.deadline_budget_ms)

    @property
    def elapsed_ms(self) -> float:
        """
        Time elapsed since t0.

        e_i = current_monotonic_time - t0
        """

        return max(
            0.0,
            (time.perf_counter() - self.t0_mono) * 1000.0
        )

    @property
    def deadline_remaining_now_ms(self) -> float:
        """
        Current remaining deadline.
        """

        return self.remaining_deadline_ms(
            time.perf_counter()
        )

    def remaining_deadline_ms(
        self,
        now_mono: float
    ) -> float:
        """
        Calculate remaining deadline at a supplied monotonic time.

        d_remaining = max(0, deadline_at - now)
        """

        now = float(now_mono)

        if not math.isfinite(now):
            raise ValueError(
                "now_mono must be finite"
            )

        return max(
            0.0,
            (self.deadline_at_mono - now) * 1000.0
        )

    def remaining_deadline_ms_at(
        self,
        now_mono: float
    ) -> float:
        """
        Explicit alias for integrations using the '_at' naming.
        """

        return self.remaining_deadline_ms(now_mono)

    # ====================================================
    # REQUEST SIZE
    # ====================================================

    @property
    def b_i(self) -> int:
        """
        Application-level request size in bytes.
        """

        return int(
            self.request_size_bytes or 0
        )

    @staticmethod
    def _format_remaining_deadline(
        value_ms: float
    ) -> str:
        """
        Encode remaining deadline using fixed-width formatting.

        Example:
            12.000 -> 000000000012.000
             0.000 -> 000000000000.000

        The Cloud service parses this string using float().
        """

        value = float(value_ms)

        if not math.isfinite(value):
            raise ValueError(
                "remaining_deadline_ms must be finite"
            )

        if value < 0:
            value = 0.0

        formatted = f"{value:0{REMAINING_DEADLINE_WIDTH}.{REMAINING_DEADLINE_DECIMALS}f}"

        if len(formatted) != REMAINING_DEADLINE_WIDTH:
            raise ValueError(
                "remaining_deadline_ms exceeds "
                "the fixed-width payload range"
            )

        return formatted

    def _encode_payload(
        self,
        remaining_deadline_ms: float
    ) -> bytes:
        """
        Encode canonical Cloud request as compact UTF-8 JSON.

        Ground-truth labels are deliberately excluded.
        """

        payload = {
            "request_id": self.request_id,

            "preprocessing_version": (
                self.preprocessing_version
            ),

            "remaining_deadline_ms": (
                self._format_remaining_deadline(
                    remaining_deadline_ms
                )
            ),

            "x": self.x.astype(float).tolist(),
        }

        return json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":")
        ).encode("utf-8")

    # ====================================================
    # M5 PAYLOAD
    # ====================================================

    def to_m5_payload(
        self,
        remaining_deadline_ms: float | None = None
    ) -> dict[str, Any]:
        """
        Return the semantic M5 request payload.

        This dictionary is useful for inspection.

        For actual transmission, use to_m5_bytes() instead.
        """

        remaining = (
            self.deadline_remaining_now_ms
            if remaining_deadline_ms is None
            else float(remaining_deadline_ms)
        )

        return {
            "request_id": self.request_id,

            "preprocessing_version": (
                self.preprocessing_version
            ),

            "remaining_deadline_ms": (
                self._format_remaining_deadline(
                    remaining
                )
            ),

            "x": self.x.astype(float).tolist(),
        }

    def to_m5_bytes(
        self,
        remaining_deadline_ms: float | None = None
    ) -> bytes:
        """
        Return the canonical UTF-8 JSON body.

        Call immediately before dispatch so Cloud receives
        a fresh remaining-deadline snapshot.

        Its byte length is always equal to request_size_bytes.
        """

        remaining = (
            self.deadline_remaining_now_ms
            if remaining_deadline_ms is None
            else float(remaining_deadline_ms)
        )

        return self._encode_payload(remaining)

    # ====================================================
    # LOGGING
    # ====================================================

    def to_log_record(self) -> dict[str, Any]:
        """
        Return a full evaluation/logging record.

        Ground truth is allowed here but must never be
        included in the Cloud inference payload.
        """

        return {
            "request_id": self.request_id,

            "source_row_index": self.source_row_index,

            "source_timestamp": self.source_timestamp,

            "t0_mono": self.t0_mono,

            "deadline_budget_ms": self.deadline_budget_ms,

            "deadline_at_mono": self.deadline_at_mono,

            "elapsed_ms": self.elapsed_ms,

            "remaining_deadline_ms": (
                self.deadline_remaining_now_ms
            ),

            "request_size_bytes": self.request_size_bytes,

            "payload_encoding": (
                "compact_json_utf8_application_body"
            ),

            "preprocessing_version": (
                self.preprocessing_version
            ),

            "scheduled_arrival_s": (
                self.scheduled_arrival_s
            ),

            "true_label": self.true_label,

            "is_synthetic": self.is_synthetic,

            "metadata": dict(self.metadata),

            "features": self.x.astype(float).tolist(),
        }