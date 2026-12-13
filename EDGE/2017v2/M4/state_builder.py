# -*- coding: utf-8 -*-
"""
M4 - STATE BUILDER

Inputs:
    - FlowRequest from M1
    - SystemState from M2
    - route_status from M2

Outputs:
    - M4Observation

Important:
    M1 uses time.perf_counter() for t0_mono and deadline_at_mono.
    M4 must preserve these values and must not convert them
    to Unix timestamps.
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

import time
import math


REQUEST_METADATA_FIELDS = {

    "request_id",
    "id",

    "timestamp",
    "source_timestamp",

    "t0_mono",
    "deadline_at_mono",

    "deadline_budget_ms",
    "deadline_total_ms",
    "deadline_ms",

    "remaining_deadline_ms",
    "deadline_remaining_ms",

    "elapsed_ms",

    "request_size_bytes",
    "request_bytes",
    "payload_bytes",
    "payload_size_bytes",
    "size_bytes",

    "true_label",
    "label",

    "x",
    "features",
    "flow_features",
    "feature_dict",

    "metadata",

    "source_row_index",
    "scheduled_arrival_s",
    "source_cycle",
    "is_synthetic",
}


# ============================================================
# GENERIC HELPERS
# ============================================================

def get_field(
    obj: Any,
    names: tuple[str, ...],
    default: Any = None
) -> Any:

    if isinstance(obj, Mapping):

        for name in names:

            if name in obj:

                return obj[name]

        return default

    for name in names:

        if hasattr(obj, name):

            return getattr(obj, name)

    return default


def object_to_dict(
    obj: Any,
    name: str
) -> dict[str, Any]:

    if isinstance(obj, Mapping):

        return dict(obj)

    if hasattr(obj, "to_dict"):

        value = obj.to_dict()

        if isinstance(value, Mapping):

            return dict(value)

    if hasattr(obj, "__dict__"):

        return dict(vars(obj))

    raise TypeError(
        f"{name} must be a mapping or an object convertible to dict."
    )


def extract_request_id(
    request: Any
) -> str:

    value = get_field(
        request,
        ("request_id", "id"),
        "unknown"
    )

    return str(value)


# ============================================================
# EXTRACT FLOW FEATURES
# ============================================================

def extract_flow_features(
    request: Any,
    feature_columns: list[str] | tuple[str, ...]
) -> dict[str, float]:
    """
    Extract the canonical 77 flow features from M1.

    Supported inputs:
        1. FlowRequest.feature_dict
        2. request.flow_features
        3. request.features
        4. request.x
        5. A dictionary containing feature names
        6. A 77-dimensional vector

    Ground-truth labels are never included.
    """

    raw = get_field(
        request,
        (
            "feature_dict",
            "flow_features",
            "features"
        ),
        None
    )

    # Handle dictionary requests containing raw feature columns.
    if raw is None and isinstance(request, Mapping):

        candidate = {
            key: value
            for key, value in request.items()
            if key not in REQUEST_METADATA_FIELDS
        }

        if candidate:
            raw = candidate

    # M1 FlowRequest stores its vector in x.
    if raw is None and hasattr(request, "x"):

        raw = getattr(request, "x")

    if hasattr(raw, "to_dict"):

        raw = raw.to_dict()

    if hasattr(raw, "tolist"):

        raw = raw.tolist()

    # --------------------------------------------------------
    # DICTIONARY
    # --------------------------------------------------------

    if isinstance(raw, Mapping):

        missing = [
            column
            for column in feature_columns
            if column not in raw
        ]

        if missing:

            raise ValueError(
                "M1 request is missing required flow features: "
                + ", ".join(missing[:10])
            )

        values = {
            column: float(raw[column])
            for column in feature_columns
        }

    # --------------------------------------------------------
    # VECTOR
    # --------------------------------------------------------

    elif isinstance(raw, (list, tuple)):

        if len(raw) != len(feature_columns):

            raise ValueError(
                f"M1 feature dimension mismatch: "
                f"expected {len(feature_columns)}, "
                f"got {len(raw)}"
            )

        values = {
            column: float(value)
            for column, value in zip(feature_columns, raw)
        }

    else:

        raise ValueError(
            "Cannot extract M1 flow features. "
            "Expected FlowRequest.feature_dict, flow_features, "
            "features or x."
        )

    # --------------------------------------------------------
    # VALIDATION
    # --------------------------------------------------------

    for key, value in values.items():

        if not math.isfinite(value):

            raise ValueError(
                f"M1 feature {key!r} is not finite."
            )

    return values


# ============================================================
# REQUEST SIZE
# ============================================================

def extract_request_size_bytes(
    request: Any
) -> float | None:

    value = get_field(
        request,
        (
            "request_size_bytes",
            "request_bytes",
            "payload_size_bytes",
            "payload_bytes",
            "size_bytes",
        ),
        None
    )

    if value is None:

        return None

    result = float(value)

    if (
        not math.isfinite(result)
        or result <= 0
    ):

        raise ValueError(
            "request_size_bytes must be finite and greater than zero."
        )

    return result


# ============================================================
# NUMERIC HELPER
# ============================================================

def as_finite_float(
    value: Any,
    field_name: str
) -> float | None:

    if value is None:

        return None

    result = float(value)

    if not math.isfinite(result):

        raise ValueError(
            f"{field_name} must be finite."
        )

    return result


# ============================================================
# M2 STATE FRESHNESS
# ============================================================

def calculate_state_age_ms(
    state_dict: dict[str, Any]
) -> float | None:
    """
    Calculate M2 state age from Unix timestamp.

    M2.timestamp is Unix epoch time.
    M2.timestamp_mono is monotonic time and must not be
    compared with time.time().
    """

    timestamp = state_dict.get(
        "timestamp"
    )

    if timestamp is None:

        return None

    if isinstance(timestamp, datetime):

        if timestamp.tzinfo is None:

            timestamp = timestamp.replace(
                tzinfo=timezone.utc
            )

        timestamp = timestamp.timestamp()

    try:

        timestamp = float(timestamp)

    except (TypeError, ValueError):

        return None

    # Ignore default/uninitialized timestamps.
    if (
        not math.isfinite(timestamp)
        or timestamp < 100_000_000
    ):

        return None

    return max(
        0.0,
        (time.time() - timestamp) * 1000.0
    )


# ============================================================
# M4 OBSERVATION
# ============================================================

@dataclass
class M4Observation:

    request_id: str

    flow_features: dict[str, float]

    request_size_bytes: float | None

    # Remaining deadline at observation-build time.
    # The policy will recalculate it after M3 finishes.
    deadline_ms: float | None

    # Original M1 deadline budget D_i.
    deadline_total_ms: float | None

    # M1 monotonic timestamps.
    t0_mono: float | None
    deadline_at_mono: float | None

    # Fallback fields for non-M1 request implementations.
    elapsed_ms: float | None

    built_at_mono: float

    # M2.
    system_state: Any

    system_state_dict: dict[str, Any]

    route_status: dict[str, Any]

    state_age_ms: float | None


# ============================================================
# STATE BUILDER
# ============================================================

class StateBuilder:

    def __init__(
        self,
        feature_columns: list[str] | tuple[str, ...]
    ):

        self.feature_columns = tuple(
            feature_columns
        )

        if not self.feature_columns:

            raise ValueError(
                "StateBuilder needs canonical M1/M3 feature_columns."
            )

    def build(
        self,
        request: Any,
        system_state: Any,
        route_status: Any
    ) -> M4Observation:

        built_at_mono = time.perf_counter()

        # ----------------------------------------------------
        # FLOW FEATURES
        # ----------------------------------------------------

        flow_features = extract_flow_features(
            request=request,
            feature_columns=self.feature_columns
        )

        # ----------------------------------------------------
        # M2 STATE
        # ----------------------------------------------------

        state_dict = object_to_dict(
            system_state,
            "M2 system_state"
        )

        status_dict = object_to_dict(
            route_status,
            "M2 route_status"
        )

        # ----------------------------------------------------
        # REQUEST METADATA
        # ----------------------------------------------------

        request_id = extract_request_id(
            request
        )

        request_size_bytes = extract_request_size_bytes(
            request
        )

        t0_mono = as_finite_float(
            get_field(
                request,
                ("t0_mono", "arrival_mono"),
                None
            ),
            "t0_mono"
        )

        deadline_at_mono = as_finite_float(
            get_field(
                request,
                ("deadline_at_mono", "deadline_mono"),
                None
            ),
            "deadline_at_mono"
        )

        deadline_total_ms = as_finite_float(
            get_field(
                request,
                (
                    "deadline_budget_ms",
                    "deadline_total_ms",
                    "deadline_ms",
                ),
                None
            ),
            "deadline_budget_ms"
        )

        # ----------------------------------------------------
        # VALIDATE M1 DEADLINE METADATA
        # ----------------------------------------------------

        if (
            t0_mono is not None
            and deadline_at_mono is not None
        ):

            derived_budget = (
                deadline_at_mono - t0_mono
            ) * 1000.0

            if derived_budget <= 0:

                raise ValueError(
                    "M1 deadline_at_mono must be later than t0_mono."
                )

            if deadline_total_ms is None:

                deadline_total_ms = derived_budget

            elif abs(
                derived_budget - deadline_total_ms
            ) > max(0.05, deadline_total_ms * 1e-4):

                raise ValueError(
                    "M1 deadline metadata is inconsistent: "
                    "deadline_at_mono - t0_mono does not match "
                    "deadline_budget_ms."
                )

        # ----------------------------------------------------
        # FALLBACK ELAPSED TIME
        # ----------------------------------------------------

        elapsed_fallback = as_finite_float(
            get_field(
                request,
                ("elapsed_ms",),
                None
            ),
            "elapsed_ms"
        )

        if deadline_total_ms is None:

            remaining_field = get_field(
                request,
                (
                    "remaining_deadline_ms",
                    "deadline_remaining_ms",
                ),
                None
            )

            # Some request implementations expose a method
            # remaining_deadline_ms(now_mono).
            if callable(remaining_field):

                remaining_field = remaining_field(
                    built_at_mono
                )

            if remaining_field is not None:

                deadline_total_ms = (
                    float(remaining_field)
                    + float(elapsed_fallback or 0.0)
                )

        if (
            deadline_total_ms is not None
            and deadline_total_ms <= 0
        ):

            raise ValueError(
                "M1 deadline budget must be positive."
            )

        # ----------------------------------------------------
        # ELAPSED AND REMAINING AT BUILD TIME
        # ----------------------------------------------------

        if t0_mono is not None:

            if deadline_at_mono is not None:

                remaining_at_build = (
                    deadline_at_mono - built_at_mono
                ) * 1000.0

            else:

                elapsed_at_build = max(
                    0.0,
                    (built_at_mono - t0_mono) * 1000.0
                )

                remaining_at_build = (
                    deadline_total_ms - elapsed_at_build
                )

            elapsed_at_build = max(
                0.0,
                (built_at_mono - t0_mono) * 1000.0
            )

        elif deadline_total_ms is not None:

            elapsed_at_build = max(
                0.0,
                float(elapsed_fallback or 0.0)
            )

            remaining_at_build = (
                deadline_total_ms - elapsed_at_build
            )

        else:

            elapsed_at_build = None
            remaining_at_build = None

        if remaining_at_build is not None:

            remaining_at_build = max(
                0.0,
                remaining_at_build
            )

        # ----------------------------------------------------
        # STATE AGE
        # ----------------------------------------------------

        state_age_ms = calculate_state_age_ms(
            state_dict
        )

        return M4Observation(

            request_id=request_id,

            flow_features=flow_features,

            request_size_bytes=request_size_bytes,

            deadline_ms=remaining_at_build,

            deadline_total_ms=deadline_total_ms,

            t0_mono=t0_mono,

            deadline_at_mono=deadline_at_mono,

            elapsed_ms=elapsed_at_build,

            built_at_mono=built_at_mono,

            system_state=system_state,

            system_state_dict=state_dict,

            route_status=status_dict,

            state_age_ms=state_age_ms,
        )