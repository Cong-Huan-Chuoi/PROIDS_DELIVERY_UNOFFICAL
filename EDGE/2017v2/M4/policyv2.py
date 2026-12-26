# -*- coding: utf-8 -*-
"""
M4 - POLICY V2
PRO-IDS / CICIDS2017v2

Implements proposal Section 3.6:

    Eq. (29): Available action set
    Eq. (30): Cloud availability conditions
    Eq. (31): Deadline-feasible action set
    Eq. (32): Predicted cost
    Eq. (33): Minimum-cost decision
    Eq. (34): Cloud-vs-Edge interpretation
    Eq. (35): Best-effort selection

Input predictions:
{
    "edge": {
        "risk_score": ...,
        "raw_latency_ms": ...,
        "eta_ms": ...,
        "latency_p95_ms": ...
    },

    "cloud": {
        ...
    }
}

Important:
    latency_p95_ms is already calibrated by M3.

    It estimates the complete dispatch-to-result-at-Edge
    interval, including request/response network transfer.

    Therefore M4 MUST NOT add RTT again.
"""

from __future__ import annotations

from typing import Any

from .action import (
    Action,
    RouteEvaluation,
)

import math
import time


class CostAwareBaselinePolicyV2:

    def __init__(
        self,
        config: dict[str, Any] | None = None
    ):

        config = dict(
            config or {}
        )

        # ----------------------------------------------------
        # 1. RISK COST
        # ----------------------------------------------------

        # From risk_predictor_metadata.json:
        #
        # C_FN  = 8
        # C_FP  = 1
        # C_MAX = 8

        self.c_max = float(
            config.get(
                "c_max",
                8.0
            )
        )
        self.lambda_r = float(config.get("lambda_r", 1.0))

        # ----------------------------------------------------
        # 2. COST WEIGHTS
        # ----------------------------------------------------

        self.lambda_t = float(
            config.get(
                "lambda_t",
                1.0
            )
        )

        self.lambda_b = float(
            config.get(
                "lambda_b",
                0.1
            )
        )

        # ----------------------------------------------------
        # 3. NORMALIZATION
        # ----------------------------------------------------

        self.b_ref = float(
            config.get(
                "b_ref_bytes",
                1024.0
            )
        )

        # ----------------------------------------------------
        # 4. CLOUD RESPONSE SIZE
        # ----------------------------------------------------

        if "cloud_response_bytes" not in config:

            raise ValueError(
                "M4 policy requires cloud_response_bytes. "
                "Set the fixed or expected response payload size "
                "measured from the M5 protocol."
            )

        self.cloud_response_bytes = float(
            config["cloud_response_bytes"]
        )

        # ----------------------------------------------------
        # 5. EXTRA TIME MARGIN
        # ----------------------------------------------------

        # Delta_a:
        # Additional time from policy decision until dispatch,
        # plus small unmodeled state variation.
        #
        # It must NOT include latency already predicted by M3.

        self.delta_edge_ms = float(
            config.get(
                "delta_edge_ms",
                0.0
            )
        )

        self.delta_cloud_ms = float(
            config.get(
                "delta_cloud_ms",
                0.0
            )
        )

        # ----------------------------------------------------
        # 6. CLOUD ADMISSION CONDITIONS
        # ----------------------------------------------------

        self.max_cloud_telemetry_age_ms = float(
            config.get(
                "max_cloud_telemetry_age_ms",
                1500.0
            )
        )

        self.require_exact_cloud_queue = bool(
            config.get(
                "require_exact_cloud_queue",
                True
            )
        )

        self.cloud_max_outstanding = config.get(
            "cloud_max_outstanding",
            None
        )

        if self.cloud_max_outstanding is not None:

            self.cloud_max_outstanding = int(
                self.cloud_max_outstanding
            )

        # ----------------------------------------------------
        # 7. NUMERICAL SETTINGS
        # ----------------------------------------------------

        self.tie_epsilon = float(
            config.get(
                "tie_epsilon",
                1e-12
            )
        )

        self._validate_config()

    # ========================================================
    # CONFIG VALIDATION
    # ========================================================

    def _validate_config(self) -> None:

        values = {

            "c_max": self.c_max,

            "lambda_r": self.lambda_r,

            "lambda_t": self.lambda_t,

            "lambda_b": self.lambda_b,

            "b_ref_bytes": self.b_ref,

            "cloud_response_bytes": self.cloud_response_bytes,

            "delta_edge_ms": self.delta_edge_ms,

            "delta_cloud_ms": self.delta_cloud_ms,

            "tie_epsilon": self.tie_epsilon,

            "max_cloud_telemetry_age_ms":
                self.max_cloud_telemetry_age_ms,
        }

        for name, value in values.items():

            if not math.isfinite(value):

                raise ValueError(
                    f"M4 policy parameter {name} must be finite."
                )

        if self.c_max <= 0:

            raise ValueError(
                "c_max must be > 0."
            )

        if self.b_ref <= 0:

            raise ValueError(
                "b_ref_bytes must be > 0."
            )

        if (
            self.lambda_r < 0
            or self.lambda_t < 0
            or self.lambda_b < 0
        ):

            raise ValueError(
                "lambda_r, lambda_t and lambda_b must be >= 0."
            )

        if self.cloud_response_bytes < 0:

            raise ValueError(
                "cloud_response_bytes must be >= 0."
            )

        if (
            self.delta_edge_ms < 0
            or self.delta_cloud_ms < 0
        ):

            raise ValueError(
                "delta_edge_ms and delta_cloud_ms must be >= 0."
            )

        if self.max_cloud_telemetry_age_ms < 0:

            raise ValueError(
                "max_cloud_telemetry_age_ms must be >= 0."
            )

        if (
            self.cloud_max_outstanding is not None
            and self.cloud_max_outstanding <= 0
        ):

            raise ValueError(
                "cloud_max_outstanding must be positive."
            )

    # ========================================================
    # NUMERIC HELPER
    # ========================================================

    @staticmethod
    def _finite(
        value: Any,
        name: str
    ) -> float:

        try:

            result = float(value)

        except (TypeError, ValueError):

            raise ValueError(
                f"{name} must be numeric."
            ) from None

        if not math.isfinite(result):

            raise ValueError(
                f"{name} must be finite."
            )

        return result

    # ========================================================
    # DELTA
    # ========================================================

    def _delta(
        self,
        route: str
    ) -> float:

        if route == "edge":

            return self.delta_edge_ms

        return self.delta_cloud_ms

    # ========================================================
    # DEADLINE CONTEXT - EQ. (3)
    # ========================================================

    def _deadline_context(
        self,
        observation: Any,
        now_mono: float
    ) -> dict[str, float | None]:
        """
        Calculate:

            D_i:
                Original deadline budget from M1.

            e_i:
                Time already used from M1 t0 until decision time.

            d_remaining:
                Remaining deadline budget.

        The time is recalculated AFTER M3 has completed.

        For canonical M1 FlowRequest:
            elapsed = (now_mono - t0_mono) * 1000
            remaining = (deadline_at_mono - now_mono) * 1000

        This automatically includes M3 inference time.
        """

        deadline_total = getattr(
            observation,
            "deadline_total_ms",
            None
        )

        t0_mono = getattr(
            observation,
            "t0_mono",
            None
        )

        deadline_at_mono = getattr(
            observation,
            "deadline_at_mono",
            None
        )

        # ----------------------------------------------------
        # CANONICAL M1 REQUEST
        # ----------------------------------------------------

        if (
            t0_mono is not None
            and deadline_at_mono is not None
        ):

            t0_mono = self._finite(
                t0_mono,
                "t0_mono"
            )

            deadline_at_mono = self._finite(
                deadline_at_mono,
                "deadline_at_mono"
            )

            elapsed = max(
                0.0,
                (now_mono - t0_mono) * 1000.0
            )

            remaining = (
                deadline_at_mono - now_mono
            ) * 1000.0

            derived_total = (
                deadline_at_mono - t0_mono
            ) * 1000.0

            if deadline_total is None:

                deadline_total = derived_total

            else:

                deadline_total = self._finite(
                    deadline_total,
                    "deadline_total_ms"
                )

                if abs(
                    deadline_total - derived_total
                ) > max(
                    0.05,
                    deadline_total * 1e-4
                ):

                    raise ValueError(
                        "M1 deadline budget and monotonic "
                        "timestamps disagree."
                    )

        # ----------------------------------------------------
        # FALLBACK REQUEST TYPE
        # ----------------------------------------------------

        else:

            if deadline_total is None:

                return {
                    "deadline_total_ms": None,
                    "elapsed_ms": None,
                    "deadline_remaining_ms": None,
                }

            deadline_total = self._finite(
                deadline_total,
                "deadline_total_ms"
            )

            elapsed_at_build = self._finite(
                getattr(
                    observation,
                    "elapsed_ms",
                    0.0
                ) or 0.0,
                "elapsed_ms"
            )

            built_at_mono = self._finite(
                getattr(
                    observation,
                    "built_at_mono",
                    now_mono
                ),
                "built_at_mono"
            )

            elapsed = max(
                0.0,
                elapsed_at_build
                + (now_mono - built_at_mono) * 1000.0
            )

            remaining = (
                deadline_total - elapsed
            )

        if (
            deadline_total is None
            or not math.isfinite(float(deadline_total))
            or deadline_total <= 0
        ):

            return {
                "deadline_total_ms": None,
                "elapsed_ms": elapsed,
                "deadline_remaining_ms": remaining,
            }

        return {

            "deadline_total_ms": float(
                deadline_total
            ),

            "elapsed_ms": float(
                elapsed
            ),

            "deadline_remaining_ms": float(
                remaining
            ),
        }

    # ========================================================
    # ROUTE AVAILABILITY - EQ. (29), (30)
    # ========================================================

    def _route_available(
        self,
        route: str,
        route_status: dict[str, Any]
    ) -> tuple[bool, str]:
        """
        M2 supplies edge_available and cloud_available.

        M4 additionally validates Cloud telemetry age,
        queue semantics and outstanding request limit.
        """

        available = bool(
            route_status.get(
                f"{route}_available",
                False
            )
        )

        if not available:

            return (
                False,
                "route_unavailable_by_m2"
            )

        # ----------------------------------------------------
        # EDGE
        # ----------------------------------------------------

        if route == "edge":

            if route_status.get(
                "edge_service_ok"
            ) is False:

                return (
                    False,
                    "edge_service_unhealthy"
                )

            return (
                True,
                "available"
            )

        # ----------------------------------------------------
        # CLOUD
        # ----------------------------------------------------

        if route_status.get(
            "cloud_service_ok"
        ) is False:

            return (
                False,
                "cloud_service_unhealthy"
            )

        if route_status.get(
            "cloud_telemetry_ok"
        ) is False:

            return (
                False,
                "cloud_telemetry_unavailable"
            )

        # Cloud telemetry freshness.
        h_c = route_status.get(
            "h_c_ms"
        )

        if h_c is not None:

            try:

                if float(h_c) > self.max_cloud_telemetry_age_ms:

                    return (
                        False,
                        "cloud_telemetry_stale"
                    )

            except (TypeError, ValueError):

                return (
                    False,
                    "invalid_cloud_telemetry_age"
                )

        # If the latency model expects an actual cloud waiting queue,
        # reject outstanding_proxy semantics.
        if (
            self.require_exact_cloud_queue
            and bool(
                route_status.get(
                    "q_c_is_proxy",
                    False
                )
            )
        ):

            return (
                False,
                "cloud_queue_is_proxy"
            )

        # Outstanding request admission limit.
        n_c = route_status.get(
            "n_c"
        )

        k_c = route_status.get(
            "cloud_max_outstanding",
            self.cloud_max_outstanding
        )

        if (
            n_c is not None
            and k_c is not None
        ):

            try:

                if int(n_c) >= int(k_c):

                    return (
                        False,
                        "cloud_outstanding_limit_reached"
                    )

            except (TypeError, ValueError):

                return (
                    False,
                    "invalid_cloud_outstanding_telemetry"
                )

        return (
            True,
            "available"
        )

    # ========================================================
    # TRANSFER BYTES - EQ. (32)
    # ========================================================

    def _transfer_bytes(
        self,
        route: str,
        observation: Any
    ) -> float | None:
        """
        Eq. (32):

            B_edge  = 0

            B_cloud = request_size_bytes
                      + cloud_response_bytes
        """

        if route == "edge":

            return 0.0

        request_size = getattr(
            observation,
            "request_size_bytes",
            None
        )

        if request_size is None:

            return None

        try:

            request_size = self._finite(
                request_size,
                "request_size_bytes"
            )

        except ValueError:

            return None

        if request_size <= 0:

            return None

        return (
            request_size
            + self.cloud_response_bytes
        )

    # ========================================================
    # PREDICTION VALIDATION
    # ========================================================

    def _read_prediction(
        self,
        prediction: Any
    ) -> dict[str, float] | None:
        """
        Expected normalized M4 input:

        {
            "risk_score": original_cost_unit,
            "raw_latency_ms": ...,
            "eta_ms": ...,
            "latency_p95_ms": ...
        }
        """

        if (
            not isinstance(prediction, dict)
            or prediction.get("error")
        ):

            return None

        risk = prediction.get("risk_score", 0.0)

        latency_p95 = prediction.get(
            "latency_p95_ms"
        )

        if latency_p95 is None:
            latency_p95 = 0.0

        try:

            risk = self._finite(
                risk,
                "risk_score"
            )

            latency_p95 = self._finite(
                latency_p95,
                "latency_p95_ms"
            )

            raw_latency = self._finite(
                prediction.get(
                    "raw_latency_ms",
                    latency_p95
                ),
                "raw_latency_ms"
            )

            eta = self._finite(
                prediction.get(
                    "eta_ms",
                    max(
                        0.0,
                        latency_p95 - raw_latency
                    )
                ),
                "eta_ms"
            )

        except ValueError:

            return None

        if (
            risk < -self.tie_epsilon
            or risk > self.c_max + self.tie_epsilon
        ):

            return None

        if (
            latency_p95 < 0
            or raw_latency < 0
            or eta < 0
        ):

            return None

        return {

            "risk_score": min(
                self.c_max,
                max(0.0, risk)
            ),

            "raw_latency_ms": raw_latency,

            "eta_ms": eta,

            "latency_p95_ms": latency_p95,
        }

    # ========================================================
    # EVALUATE ONE ROUTE
    # ========================================================

    def evaluate_route(
        self,
        route: str,
        observation: Any,
        prediction: dict[str, Any],
        deadline_context: dict[str, float | None]
    ) -> RouteEvaluation:

        result = RouteEvaluation(
            route=route
        )

        # ----------------------------------------------------
        # A. AVAILABILITY
        # ----------------------------------------------------

        available, availability_reason = (
            self._route_available(
                route=route,
                route_status=observation.route_status
            )
        )

        result.available = available

        if not available:

            result.reason = availability_reason

            return result

        # ----------------------------------------------------
        # B. M3 PREDICTION
        # ----------------------------------------------------

        predicted = self._read_prediction(
            prediction
        )

        if predicted is None:

            result.reason = (
                "invalid_or_missing_prediction"
            )

            return result

        # ----------------------------------------------------
        # C. DEADLINE PARAMETERS
        # ----------------------------------------------------

        deadline_total = deadline_context[
            "deadline_total_ms"
        ]

        elapsed = deadline_context[
            "elapsed_ms"
        ]

        deadline_remaining = deadline_context[
            "deadline_remaining_ms"
        ]

        if (
            deadline_total is None
            or elapsed is None
            or deadline_remaining is None
            or deadline_total <= 0
        ):

            result.reason = "invalid_deadline"

            return result

        # ----------------------------------------------------
        # D. TRANSFER SIZE
        # ----------------------------------------------------

        transfer_bytes = self._transfer_bytes(
            route=route,
            observation=observation
        )

        if transfer_bytes is None:

            result.reason = (
                "request_transfer_size_missing"
            )

            return result

        # ----------------------------------------------------
        # E. STORE PREDICTIONS
        # ----------------------------------------------------

        result.prediction_valid = True

        result.risk_score = predicted[
            "risk_score"
        ]

        result.raw_latency_ms = predicted[
            "raw_latency_ms"
        ]

        result.eta_ms = predicted[
            "eta_ms"
        ]

        result.latency_p95_ms = predicted[
            "latency_p95_ms"
        ]

        result.delta_ms = self._delta(
            route
        )

        result.elapsed_ms = elapsed

        result.deadline_total_ms = deadline_total

        result.deadline_remaining_ms = deadline_remaining

        result.transfer_bytes = transfer_bytes

        # ----------------------------------------------------
        # F. PREDICTED COMPLETION TIME
        # ----------------------------------------------------

        # M3's calibrated P95 is already the complete
        # dispatch-to-result-at-Edge duration.
        #
        # It already includes:
        #   - request transmission
        #   - Cloud queue
        #   - detector inference
        #   - response transmission
        #
        # Do NOT add M2 RTT here.

        predicted_dispatch_time = (
            result.latency_p95_ms
            + result.delta_ms
        )

        predicted_total_time = (
            elapsed
            + predicted_dispatch_time
        )

        result.predicted_dispatch_to_completion_ms = (
            predicted_dispatch_time
        )

        result.predicted_total_completion_ms = (
            predicted_total_time
        )

        # ----------------------------------------------------
        # G. DEADLINE FEASIBILITY - EQ. (31)
        # ----------------------------------------------------

        # F_i = {a: Q_hat_a + delta_a <= d_remaining}

        result.deadline_feasible = (
            predicted_dispatch_time
            <= deadline_remaining
        )

        # ----------------------------------------------------
        # H. COST FUNCTION - EQ. (32)
        # ----------------------------------------------------

        # Component 1:
        # Normalized predicted classification risk.
        risk_component = (
            self.lambda_r * result.risk_score
            / self.c_max
        )

        # Component 2:
        # Normalized total completion time.
        #
        # Includes time already consumed before M4 decision.
        latency_component = (
            self.lambda_t
            * predicted_total_time
            / deadline_total
        )

        # Component 3:
        # Normalized communication bytes.
        transmission_component = (
            self.lambda_b
            * transfer_bytes
            / self.b_ref
        )

        result.risk_component = risk_component

        result.latency_component = latency_component

        result.transmission_component = (
            transmission_component
        )

        # Eq. (32) is used to rank only feasible candidates.
        if result.deadline_feasible:

            result.total_cost = (
                risk_component
                + latency_component
                + transmission_component
            )

            result.reason = "deadline_feasible"

        else:

            # Keep component values for diagnostics.
            # The actual route selection will follow Eq. (35).
            result.total_cost = None

            result.reason = "predicted_deadline_miss"

        return result

    # ========================================================
    # MAIN DECISION - EQ. (31)-(35)
    # ========================================================

    def decide(
        self,
        observation: Any,
        predictions: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        """
        Return:
            action
            reason
            candidates
            selected_metrics
        """

        # ----------------------------------------------------
        # STEP 1 - DECISION TIMESTAMP
        # ----------------------------------------------------

        # Sample after M3 has finished.
        # Therefore M3 inference time is included in e_i.
        decision_mono = time.perf_counter()

        deadline_context = self._deadline_context(
            observation=observation,
            now_mono=decision_mono
        )

        deadline_total = deadline_context[
            "deadline_total_ms"
        ]

        elapsed = deadline_context[
            "elapsed_ms"
        ]

        deadline_remaining = deadline_context[
            "deadline_remaining_ms"
        ]

        # ----------------------------------------------------
        # STEP 2 - VALIDATE DEADLINE
        # ----------------------------------------------------

        if (
            deadline_total is None
            or elapsed is None
            or deadline_remaining is None
            or deadline_total <= 0
        ):

            return {

                "action": Action.REJECT,

                "reason": "deadline_missing_or_invalid",

                "candidates": {},

                "selected_metrics": {
                    "deadline_context": deadline_context
                },
            }

        if deadline_remaining <= 0:

            return {

                "action": Action.REJECT,

                "reason": "deadline_expired_before_dispatch",

                "candidates": {},

                "selected_metrics": {
                    "deadline_context": deadline_context
                },
            }

        # ----------------------------------------------------
        # STEP 3 - EVALUATE BOTH ROUTES
        # ----------------------------------------------------

        candidates = {

            route: self.evaluate_route(
                route=route,

                observation=observation,

                prediction=predictions.get(
                    route,
                    {}
                ),

                deadline_context=deadline_context
            )

            for route in ("edge", "cloud")
        }

        valid_candidates = [

            candidate

            for candidate in candidates.values()

            if (
                candidate.available
                and candidate.prediction_valid
            )
        ]

        if not valid_candidates:

            any_available = any(
                candidate.available
                for candidate in candidates.values()
            )

            return {

                "action": Action.REJECT,

                "reason": (
                    "no_valid_prediction_for_available_routes"
                    if any_available
                    else "no_route_available"
                ),

                "candidates": candidates,

                "selected_metrics": {
                    "deadline_context": deadline_context
                },
            }

        # ----------------------------------------------------
        # STEP 4 - FEASIBLE ACTION SET - EQ. (31)
        # ----------------------------------------------------

        feasible_candidates = [

            candidate

            for candidate in valid_candidates

            if candidate.deadline_feasible
        ]

        # ----------------------------------------------------
        # STEP 5 - NORMAL DECISION - EQ. (32), (33)
        # ----------------------------------------------------

        if feasible_candidates:

            # Lowest total cost wins.
            #
            # If the costs tie, select Edge to reduce
            # communication, as stated in the proposal.

            selected = min(

                feasible_candidates,

                key=lambda item: (
                    float(item.total_cost),
                    0 if item.route == "edge" else 1
                )
            )

            action = (
                Action.EDGE
                if selected.route == "edge"
                else Action.CLOUD
            )

            selection_rule = "eq_32_eq_33"

            reason = (
                f"{selected.route}_minimum_predicted_cost"
            )

        # ----------------------------------------------------
        # STEP 6 - BEST EFFORT - EQ. (35)
        # ----------------------------------------------------

        else:

            # No route is predicted to meet the deadline.
            #
            # Select:
            #     argmin (Q_hat_a + delta_a)
            #
            # Do NOT use Eq. (32) for this case.
            #
            # This is best-effort, not a deadline-feasible decision.

            selected = min(

                valid_candidates,

                key=lambda item: (
                    float(
                        item.predicted_dispatch_to_completion_ms
                    ),
                    0 if item.route == "edge" else 1
                )
            )

            action = (
                Action.EDGE
                if selected.route == "edge"
                else Action.CLOUD
            )

            selection_rule = "eq_35_best_effort"

            reason = "best_effort_predicted_deadline_miss"

        # ----------------------------------------------------
        # STEP 7 - SELECTED METRICS
        # ----------------------------------------------------

        selected_metrics = {

            "selection_rule": selection_rule,

            "selected_route": selected.route,

            "risk_score_cost": selected.risk_score,

            "risk_component": selected.risk_component,

            "raw_latency_ms": selected.raw_latency_ms,

            "eta_ms": selected.eta_ms,

            "latency_p95_ms": selected.latency_p95_ms,

            "elapsed_ms": elapsed,

            "deadline_total_ms": deadline_total,

            "deadline_remaining_ms": deadline_remaining,

            "delta_ms": selected.delta_ms,

            "predicted_dispatch_to_completion_ms": (
                selected.predicted_dispatch_to_completion_ms
            ),

            "predicted_total_completion_ms": (
                selected.predicted_total_completion_ms
            ),

            "transfer_bytes": selected.transfer_bytes,

            "latency_component": selected.latency_component,

            "transmission_component": (
                selected.transmission_component
            ),

            "total_cost": selected.total_cost,

            "deadline_feasible": selected.deadline_feasible,

            "c_max": self.c_max,

            "lambda_t": self.lambda_t,

            "lambda_b": self.lambda_b,

            "b_ref_bytes": self.b_ref,

            # Diagnostic confirming that M4 did not add RTT again.
            "rtt_added_by_m4_ms": 0.0,

            "decision_mono": decision_mono,
        }

        if not selected.deadline_feasible:

            selected_metrics["warning"] = (
                "No available route is predicted to meet the remaining "
                "deadline. This is a best-effort decision, not a "
                "deadline-feasible decision."
            )

        return {

            "action": action,

            "reason": reason,

            "candidates": candidates,

            "selected_metrics": selected_metrics,
        }


# ============================================================
# BACKWARD COMPATIBILITY
# ============================================================

# Older code may still import CostAwareBaselinePolicy.
CostAwareBaselinePolicy = CostAwareBaselinePolicyV2

# Retain the previous candidate symbol.
PolicyV2Candidate = RouteEvaluation
