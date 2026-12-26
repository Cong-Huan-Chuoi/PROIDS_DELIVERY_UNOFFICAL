# -*- coding: utf-8 -*-
"""
M4 - ADAPTIVE OFFLOADING CONTROLLER
PRO-IDS / CICIDS2017v2

M1:
    FlowRequest
    - request_id
    - feature_dict
    - request_size_bytes
    - deadline_budget_ms
    - t0_mono
    - deadline_at_mono

M2:
    SystemMonitor.get_state()
    SystemMonitor.route_status()

M3:
    PredictorManager.predict(
        flow_features,
        system_state,
        request_size_bytes
    )

M4:
    CostAwareBaselinePolicyV2

M5:
    Executes only the selected detector.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from M1.request import FlowRequest
from M1.schema import FEATURE_COLUMNS

import os
import math
import time

from .action import (
    Action,
    Decision,
)

from .state_builder import (
    StateBuilder,
)

from .policyv2 import (
    CostAwareBaselinePolicyV2,
)

from .logger import (
    M4Logger,
)



# PRO-IDS B4.5.3B - M3 profiling integration.
from M3.profiling import (
    begin_profile as _b453_begin,
    end_profile as _b453_end,
    profile_start as _b453_start,
    profile_end as _b453_finish,
)

class M4Controller:

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        system_monitor: Any = None,
        predictor_manager: Any = None,
        *,
        decision_mode: str | None = None,
        force_route: str | None = None,
    ):

        config = dict(
            config or {}
        )

        # ----------------------------------------------------
        # ACCEPT FULL CONFIG OR M4 CONFIG
        # ----------------------------------------------------

        if "m4" in config:

            self.config = dict(
                config["m4"]
            )

        else:

            self.config = config

        # ----------------------------------------------------
        # M2
        # ----------------------------------------------------

        self.system_monitor = system_monitor

        # ----------------------------------------------------
        # M3
        # ----------------------------------------------------

        # PRO-IDS B2: optional deadline check before M3.
        self.skip_expired = os.getenv("PROIDS_SKIP_EXPIRED") == "1"

        self.predictor_manager = predictor_manager

        if self.predictor_manager is None:

            raise ValueError(
                "M4 requires an M3 PredictorManager."
            )

        self.decision_mode = self._resolve_decision_mode(self.config, decision_mode)
        self.force_route = self._resolve_force_route(self.config, force_route)

        policy_config = dict(self.config.get("policy", {}))
        base_lambdas = {
            "lambda_r": float(policy_config.get("lambda_r", 1.0)),
            "lambda_t": float(policy_config.get("lambda_t", 1.0)),
            "lambda_b": float(policy_config.get("lambda_b", 0.1)),
        }
        self.effective_lambdas = dict(base_lambdas)
        if self.decision_mode == "risk_only":
            self.effective_lambdas.update(lambda_t=0.0, lambda_b=0.0)
        elif self.decision_mode == "latency_only":
            self.effective_lambdas.update(lambda_r=0.0, lambda_b=0.0)
        policy_config.update(self.effective_lambdas)

        risk_predictor = getattr(
            self.predictor_manager,
            "risk_predictor",
            None
        )

        if risk_predictor is None and self.decision_mode != "latency_only":

            raise ValueError(
                "M4 requires M3 RiskPredictor to be enabled. "
                "PredictorManager must expose "
                "risk_predictor.feature_columns."
            )

        feature_source = risk_predictor or getattr(self.predictor_manager, "latency_predictor", None)
        feature_columns = getattr(
            feature_source,
            "feature_columns",
            None
        )

        if not feature_columns and self.decision_mode == "latency_only":
            feature_columns = FEATURE_COLUMNS

        if not feature_columns:

            raise ValueError(
                "M3 RiskPredictor.feature_columns is empty."
            )

        # ----------------------------------------------------
        # STATE BUILDER
        # ----------------------------------------------------

        self.state_builder = StateBuilder(
            feature_columns=feature_columns
        )

        # ----------------------------------------------------
        # POLICY V2
        # ----------------------------------------------------

        self.policy = CostAwareBaselinePolicyV2(
            policy_config
        )

        # ----------------------------------------------------
        # RISK VALUE UNIT
        # ----------------------------------------------------

        # Supported:
        #
        # cost:
        #   M3 returns original risk cost [0, C_MAX].
        #
        # normalized:
        #   M3 returns cost/C_MAX in [0,1].
        #
        # auto:
        #   Uses risk_c_max/C_MAX metadata when available.
        #   Otherwise assumes the archived M3 output is normalized.

        self.risk_value_unit = str(
            policy_config.get(
                "risk_value_unit",
                "auto"
            )
        ).strip().lower()

        if self.risk_value_unit not in (
            "auto",
            "cost",
            "normalized"
        ):

            raise ValueError(
                "m4.policy.risk_value_unit must be "
                "'auto', 'cost' or 'normalized'."
            )

        # ----------------------------------------------------
        # M2 STATE FRESHNESS
        # ----------------------------------------------------

        self.max_state_age_ms = float(
            self.config.get(
                "max_state_age_ms",
                0.0
            )
        )

        self.require_state_timestamp = bool(
            self.config.get(
                "require_state_timestamp",
                False
            )
        )

        if (
            not math.isfinite(self.max_state_age_ms)
            or self.max_state_age_ms < 0
        ):

            raise ValueError(
                "m4.max_state_age_ms must be finite and >= 0."
            )

        # ----------------------------------------------------
        # LOGGER
        # ----------------------------------------------------

        logger_config = dict(
            self.config.get(
                "logger",
                {}
            )
        )

        self.logger = None

        if bool(
            logger_config.get(
                "enabled",
                True
            )
        ):

            log_path = logger_config.get(
                "path",
                "M4/results/m4_decisions.jsonl"
            )

            self.logger = M4Logger(
                log_path
            )

    @staticmethod
    def _resolve_decision_mode(config: dict[str, Any], cli_value: str | None = None) -> str:
        policy = config.get("policy", {}) or {}
        value = cli_value if cli_value is not None else os.environ.get("PROIDS_DECISION_MODE")
        if value is None:
            value = policy.get("decision_mode", "auto")
        value = str(value).strip().lower()
        if value not in {"auto", "risk_only", "latency_only"}:
            raise ValueError("decision_mode must be auto, risk_only or latency_only")
        return value

    @staticmethod
    def _resolve_force_route(config: dict[str, Any], cli_value: str | None = None) -> str:
        value = cli_value if cli_value is not None else os.environ.get("PROIDS_FORCE_ROUTE")
        if value is None:
            value = config.get("force_route", "auto")
        value = str(value).strip().lower()
        if value not in {"auto", "edge", "cloud"}:
            raise ValueError("force_route must be auto, edge or cloud")
        return value

    def _runtime_context(self, predictors_invoked: list[str], *, forced: bool = False) -> dict[str, Any]:
        return {
            "decision_mode": self.decision_mode,
            "predictors_invoked": list(predictors_invoked),
            "predictor_skip_implemented": self.decision_mode != "auto" or forced,
            "effective_lambda_r": self.effective_lambdas["lambda_r"],
            "effective_lambda_t": self.effective_lambdas["lambda_t"],
            "effective_lambda_b": self.effective_lambdas["lambda_b"],
            "force_route": self.force_route,
            "forced": forced,
        }

    # ========================================================
    # M2 INTERFACE
    # ========================================================

    def _get_system_state(
        self,
        supplied_state: Any = None
    ) -> Any:

        if supplied_state is not None:

            return supplied_state

        if self.system_monitor is None:

            raise RuntimeError(
                "M2 SystemMonitor is not configured."
            )

        return self.system_monitor.get_state()

    def _get_route_status(
        self,
        supplied_status: Any = None
    ) -> Any:

        if supplied_status is not None:

            return supplied_status

        if self.system_monitor is None:

            raise RuntimeError(
                "M2 SystemMonitor is not configured."
            )

        return self.system_monitor.route_status()

    # ========================================================
    # M3 PREDICTION
    # ========================================================

    def _predict(
        self,
        observation: Any,
        request: Any = None
    ) -> dict[str, dict[str, Any]]:
        """
        Call the M3 PredictorManager.

        Current API:

            PredictorManager.predict(
                flow_features,
                system_state,
                request_size_bytes
            )

        M3 returns risk_edge/risk_cloud and latency_edge/cloud.
        """

        predictor_input = (
            request
            if isinstance(request, FlowRequest)
            else observation.flow_features
        )

        b453_manager_start = _b453_start()

        if self.decision_mode == "auto":
            raw_result = self.predictor_manager.predict(
                flow_features=predictor_input,
                system_state=observation.system_state,
                request_size_bytes=observation.request_size_bytes,
            )
            self._predictors_invoked = ["risk", "latency"]
        elif self.decision_mode == "risk_only":
            predictor = getattr(self.predictor_manager, "risk_predictor", None)
            if predictor is None:
                raise RuntimeError("risk_only requires risk_predictor")
            raw_result = predictor.predict(predictor_input)
            self._predictors_invoked = ["risk"]
        else:
            predictor = getattr(self.predictor_manager, "latency_predictor", None)
            if predictor is None:
                raise RuntimeError("latency_only requires latency_predictor")
            raw_result = predictor.predict(
                flow_features=predictor_input,
                system_state=observation.system_state,
                request_size_bytes=observation.request_size_bytes,
            )
            self._predictors_invoked = ["latency"]

        _b453_finish(
            "m3_total_ms",
            b453_manager_start,
        )

        b453_normalization_start = _b453_start()

        b453_normalized = self._normalize_predictions(
            raw_result
        )

        _b453_finish(
            "m4_normalization_ms",
            b453_normalization_start,
        )

        return b453_normalized

    # ========================================================
    # RISK NORMALIZATION
    # ========================================================

    def _risk_to_cost(
        self,
        raw_result: dict[str, Any],
        route: str,
        route_result: dict[str, Any] | None = None,
    ) -> float | None:
        """
        Convert M3 risk output into original classification-cost units.

        Metadata:
            C_FN = 8
            C_FP = 1
            C_MAX = 8

        Supported M3 output examples:

        New M3:
            risk_edge = 0.40        # original cost
            risk_edge_normalized = 0.05
            risk_c_max = 8.0

        Older M3:
            risk_edge = 0.05        # cost/C_MAX
            no risk_c_max field

        Explicit keys such as risk_edge_cost and
        risk_edge_normalized always take precedence.
        """

        route_result = route_result or {}

        c_max = self.policy.c_max

        # ----------------------------------------------------
        # CASE 1 - EXPLICIT COST FIELD
        # ----------------------------------------------------

        cost_value = raw_result.get(
            f"risk_{route}_cost"
        )

        if cost_value is None:

            cost_value = route_result.get(
                "risk_score_cost"
            )

        if cost_value is not None:

            unit = "cost"

            value = float(
                cost_value
            )

        else:

            # ------------------------------------------------
            # CASE 2 - EXPLICIT NORMALIZED FIELD
            # ------------------------------------------------

            normalized_value = raw_result.get(
                f"risk_{route}_normalized"
            )

            if normalized_value is None:

                normalized_value = route_result.get(
                    "risk_score_normalized"
                )

            if normalized_value is not None:

                unit = "normalized"

                value = float(
                    normalized_value
                )

            else:

                # --------------------------------------------
                # CASE 3 - BASIC risk_edge / risk_cloud FIELD
                # --------------------------------------------

                value_obj = raw_result.get(
                    f"risk_{route}"
                )

                if value_obj is None:

                    value_obj = route_result.get(
                        "risk_score"
                    )

                if value_obj is None:

                    return None

                value = float(
                    value_obj
                )

                unit = self.risk_value_unit

                if unit == "auto":

                    # New M3 exposes C_MAX metadata when
                    # risk_edge/risk_cloud are original costs.
                    #
                    # Archived M3 does not expose C_MAX and
                    # returns normalized costs in [0,1].

                    has_cost_metadata = (

                        raw_result.get("risk_c_max") is not None

                        or raw_result.get("C_MAX") is not None

                        or route_result.get("risk_c_max") is not None
                    )

                    unit = (
                        "cost"
                        if has_cost_metadata
                        else "normalized"
                    )

        # ----------------------------------------------------
        # VALIDATE VALUE
        # ----------------------------------------------------

        if not math.isfinite(value):

            raise ValueError(
                f"M3 risk_{route} is not finite."
            )

        # ----------------------------------------------------
        # CONVERT TO ORIGINAL COST UNITS
        # ----------------------------------------------------

        if unit == "normalized":

            if (
                value < -1e-9
                or value > 1.0 + 1e-9
            ):

                raise ValueError(
                    f"M3 normalized risk_{route} must be in [0,1], "
                    f"got {value}."
                )

            value *= c_max

        elif unit != "cost":

            raise ValueError(
                f"Unsupported risk unit: {unit}"
            )

        # ----------------------------------------------------
        # CHECK [0, C_MAX]
        # ----------------------------------------------------

        if (
            value < -1e-8
            or value > c_max + 1e-6
        ):

            raise ValueError(
                f"M3 risk_{route}={value} is outside [0,{c_max}]. "
                "Check risk_value_unit and "
                "risk_predictor_metadata.json."
            )

        return min(
            c_max,
            max(0.0, value)
        )

    # ========================================================
    # LATENCY OUTPUT NORMALIZATION
    # ========================================================

    @staticmethod
    def _get_latency_dict(
        raw_result: dict[str, Any],
        route: str,
        route_result: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:

        route_result = route_result or {}

        latency = raw_result.get(
            f"latency_{route}"
        )

        if latency is None:

            latency = route_result.get(
                "latency"
            )

        if (
            latency is None
            and route_result.get("latency_p95_ms") is not None
        ):

            latency = route_result

        if isinstance(
            latency,
            (int, float)
        ):

            return {
                "latency_p95_ms": latency
            }

        if isinstance(
            latency,
            Mapping
        ):

            return dict(
                latency
            )

        return None

    # ========================================================
    # NORMALIZE COMPLETE M3 OUTPUT
    # ========================================================

    def _normalize_predictions(
        self,
        raw_result: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """
        Convert M3 output into the exact format required by Policy V2.

        Output:

        {
            "edge": {
                "risk_score": original_cost,
                "risk_score_normalized": cost/C_MAX,
                "latency_p95_ms": ...,
                "raw_latency_ms": ...,
                "eta_ms": ...
            },

            "cloud": {
                ...
            }
        }
        """

        if not isinstance(
            raw_result,
            Mapping
        ):

            raise TypeError(
                "M3 PredictorManager.predict() must return a dictionary."
            )

        raw_result = dict(
            raw_result
        )

        # ----------------------------------------------------
        # VALIDATE M3 C_MAX
        # ----------------------------------------------------

        m3_c_max = raw_result.get(
            "risk_c_max",
            raw_result.get("C_MAX")
        )

        if m3_c_max is not None:

            m3_c_max = float(
                m3_c_max
            )

            if (
                not math.isfinite(m3_c_max)
                or abs(
                    m3_c_max - self.policy.c_max
                ) > 1e-6
            ):

                raise ValueError(
                    f"M3/M4 C_MAX mismatch: "
                    f"M3={m3_c_max}, "
                    f"M4={self.policy.c_max}. "
                    "Match risk_predictor_metadata.json "
                    "(C_FN=8, C_FP=1, C_MAX=8)."
                )

        normalized = {}

        # ----------------------------------------------------
        # EDGE AND CLOUD
        # ----------------------------------------------------

        for route in (
            "edge",
            "cloud"
        ):

            route_result = raw_result.get(
                route
            )

            if not isinstance(
                route_result,
                Mapping
            ):

                route_result = {}

            else:

                route_result = dict(
                    route_result
                )

            # ------------------------------------------------
            # RISK
            # ------------------------------------------------

            try:

                risk_cost = self._risk_to_cost(
                    raw_result=raw_result,
                    route=route,
                    route_result=route_result
                )

            except (TypeError, ValueError) as exc:

                normalized[route] = {
                    "error": (
                        f"invalid_risk_prediction: {exc}"
                    )
                }

                continue

            # ------------------------------------------------
            # LATENCY
            # ------------------------------------------------

            latency = self._get_latency_dict(
                raw_result=raw_result,
                route=route,
                route_result=route_result
            )

            risk_missing = risk_cost is None
            if risk_missing:
                risk_cost = 0.0

            latency_missing = latency is None
            if latency is None:
                latency = {"latency_p95_ms": 0.0, "raw_latency_ms": 0.0, "eta_ms": 0.0}
            elif latency.get("error"):
                normalized[route] = {"error": f"latency_{route}_missing_or_invalid"}
                continue

            p95 = latency.get(
                "latency_p95_ms",
                latency.get(
                    "latency_q_ms",
                    latency.get("p95_ms")
                )
            )

            if p95 is None:

                normalized[route] = {
                    "error": (
                        f"latency_{route}_p95_missing"
                    )
                }

                continue

            try:

                p95 = float(
                    p95
                )

                raw_latency = float(
                    latency.get(
                        "raw_latency_ms",
                        p95
                    )
                )

                eta = float(
                    latency.get(
                        "eta_ms",
                        max(
                            0.0,
                            p95 - raw_latency
                        )
                    )
                )

            except (TypeError, ValueError):

                normalized[route] = {
                    "error": (
                        f"latency_{route}_non_numeric"
                    )
                }

                continue

            # ------------------------------------------------
            # LATENCY VALIDATION
            # ------------------------------------------------

            latency_values = (
                p95,
                raw_latency,
                eta
            )

            if not all(
                math.isfinite(value)
                for value in latency_values
            ):

                normalized[route] = {
                    "error": (
                        f"latency_{route}_non_finite"
                    )
                }

                continue

            if (
                p95 < 0
                or raw_latency < 0
                or eta < 0
            ):

                normalized[route] = {
                    "error": (
                        f"latency_{route}_negative"
                    )
                }

                continue

            # ------------------------------------------------
            # FINAL NORMALIZED ROUTE OUTPUT
            # ------------------------------------------------

            normalized[route] = {

                "risk_score": risk_cost,

                "risk_score_normalized": (
                    risk_cost / self.policy.c_max
                ),

                "latency_p95_ms": p95,

                "raw_latency_ms": raw_latency,

                "eta_ms": eta,

                "quantile": latency.get(
                    "quantile",
                    latency.get("p")
                ),

                "mode": latency.get(
                    "mode"
                ),

                "ui": latency.get(
                    "ui"
                ),
                "risk_prediction_missing": risk_missing,
                "latency_prediction_missing": latency_missing,
            }

        return normalized

    # ========================================================
    # GENERIC OBJECT CONVERSION
    # ========================================================

    @staticmethod
    def _as_dict(
        value: Any,
        name: str
    ) -> dict[str, Any]:

        if isinstance(
            value,
            Mapping
        ):

            return dict(
                value
            )

        if hasattr(
            value,
            "to_dict"
        ):

            converted = value.to_dict()

            if isinstance(
                converted,
                Mapping
            ):

                return dict(
                    converted
                )

        if hasattr(
            value,
            "__dict__"
        ):

            return dict(
                vars(value)
            )

        raise TypeError(
            f"{name} cannot be converted to dict."
        )

    # ========================================================
    # CREATE DECISION
    # ========================================================

    def _create_decision(
        self,
        request_id: str,
        action: Action,
        reason: str,
        deadline_ms: float | None = None,
        state_age_ms: float | None = None,
        candidates: dict[str, Any] | None = None,
        selected_metrics: dict[str, Any] | None = None,
        decision_context: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> Decision:

        decision = Decision(

            request_id=request_id,

            action=action,

            reason=reason,

            candidates=candidates or {},

            selected_metrics=selected_metrics or {},

            deadline_ms=deadline_ms,

            state_age_ms=state_age_ms,

            decision_context=decision_context or {},

            error=error,

            timestamp=time.time()
        )

        if self.logger is not None:

            # PRO-IDS B3.1: measure synchronous M4 logging.
            logger_start_mono = time.perf_counter()

            self.logger.log(
                decision
            )

            logger_end_mono = time.perf_counter()

            # Stored in the M5 request record after logging.
            decision.decision_context.update({
                "logger_start_mono": logger_start_mono,
                "logger_end_mono": logger_end_mono,
                "logger_elapsed_ms": (
                    logger_end_mono - logger_start_mono
                ) * 1000.0,
            })

        return decision

    # ========================================================
    # MAIN DECISION API
    # ========================================================

    def decide(
        self,
        request: Any,
        predictions: dict[str, Any] | None = None,
        system_state: Any = None,
        route_status: Any = None,
    ) -> Decision:
        """
        Main M4 entry point.

        Parameters
        ----------
        request:
            FlowRequest from M1.

        predictions:
            Optional raw M3 output.
            Used for testing the controller without running M3.

        system_state:
            Optional M2 SystemState.
            If omitted, M4 calls SystemMonitor.get_state().

        route_status:
            Optional M2 route status.
            If omitted, M4 calls SystemMonitor.route_status().

        Returns
        -------
        Decision:
            decision.action is one of:
                Action.EDGE
                Action.CLOUD
                Action.REJECT
        """

        # ----------------------------------------------------
        # STEP 1 - REQUEST ID
        # ----------------------------------------------------

        if isinstance(
            request,
            Mapping
        ):

            request_id = str(
                request.get(
                    "request_id",
                    request.get("id", "unknown")
                )
            )

        else:

            request_id = str(
                getattr(
                    request,
                    "request_id",
                    getattr(
                        request,
                        "id",
                        "unknown"
                    )
                )
            )

        observation = None

        try:

            # ------------------------------------------------
            # STEP 2 - GET M2 STATE
            # ------------------------------------------------

            # PRO-IDS B4.5.2 - M4 timing.
            b452_start = time.perf_counter()
            state = self._get_system_state(
                system_state
            )

            status = self._get_route_status(
                route_status
            )

            # ------------------------------------------------
            # STEP 3 - BUILD OBSERVATION
            # ------------------------------------------------

            b452_state_end = time.perf_counter()

            observation = self.state_builder.build(

                request=request,

                system_state=state,

                route_status=status
            )

            b452_observation_end = time.perf_counter()

            request_id = observation.request_id

            # ------------------------------------------------
            # STEP 4 - STATE FRESHNESS
            # ------------------------------------------------

            if (
                self.require_state_timestamp
                and observation.state_age_ms is None
            ):

                return self._create_decision(

                    request_id=request_id,

                    action=Action.REJECT,

                    reason="m2_state_timestamp_missing",

                    deadline_ms=observation.deadline_ms,

                    state_age_ms=None
                )

            if (
                self.max_state_age_ms > 0
                and observation.state_age_ms is not None
                and observation.state_age_ms > self.max_state_age_ms
            ):

                return self._create_decision(

                    request_id=request_id,

                    action=Action.REJECT,

                    reason="stale_m2_state",

                    deadline_ms=observation.deadline_ms,

                    state_age_ms=observation.state_age_ms
                )

            # ------------------------------------------------
            # STEP 5 - INITIAL ROUTE ADMISSION CHECK
            # ------------------------------------------------

            initial_available = any(

                bool(
                    observation.route_status.get(
                        f"{route}_available",
                        False
                    )
                )

                for route in (
                    "edge",
                    "cloud"
                )
            )

            if not initial_available:

                return self._create_decision(

                    request_id=request_id,

                    action=Action.REJECT,

                    reason="no_route_available_at_admission_check",

                    deadline_ms=observation.deadline_ms,

                    state_age_ms=observation.state_age_ms,

                    decision_context={
                        "route_status": observation.route_status
                    }
                )

            # Force route only after freshness and admission checks, and before
            # invoking any predictor. Forced execution deliberately bypasses
            # both prediction and policy scoring.
            if self.force_route in ("edge", "cloud"):
                target_available = bool(observation.route_status.get(f"{self.force_route}_available", False))
                runtime = self._runtime_context([], forced=True)
                context = {
                    "force_route": self.force_route,
                    "policy_runtime": runtime,
                    "route_status": observation.route_status,
                    "request_size_bytes": observation.request_size_bytes,
                    "deadline_total_ms": observation.deadline_total_ms,
                    "t0_mono": observation.t0_mono,
                    "deadline_at_mono": observation.deadline_at_mono,
                }
                if not target_available:
                    return self._create_decision(
                        request_id=request_id,
                        action=Action.REJECT,
                        reason=f"forced_{self.force_route}_unavailable",
                        deadline_ms=observation.deadline_ms,
                        state_age_ms=observation.state_age_ms,
                        decision_context=context,
                    )
                return self._create_decision(
                    request_id=request_id,
                    action=Action.EDGE if self.force_route == "edge" else Action.CLOUD,
                    reason=f"forced_{self.force_route}",
                    deadline_ms=observation.deadline_ms,
                    state_age_ms=observation.state_age_ms,
                    decision_context=context,
                )

            # ------------------------------------------------
            # STEP 6 - M3 PREDICTION
            # ------------------------------------------------

            # PRO-IDS B2: avoid M3 work for expired requests.
            # Policy V2 still performs its own deadline validation.
            skip_m3 = (
                self.skip_expired
                and predictions is None
                and isinstance(request, FlowRequest)
                and observation.t0_mono is not None
                and observation.deadline_at_mono is not None
                and time.perf_counter() >= observation.deadline_at_mono
            )

            b452_admission_end = time.perf_counter()
            b452_predict_call_ms = None
            b453_profile_data = None
            b452_prediction_path = (
                "skipped_expired"
                if skip_m3
                else (
                    "executed"
                    if predictions is None
                    else "provided"
                )
            )

            if skip_m3:
                normalized_predictions = {}

            elif predictions is None:

                b453_token, b453_profile_data = _b453_begin()

                try:
                    b452_predict_start = time.perf_counter()

                    normalized_predictions = self._predict(
                        observation=observation,
                        request=request,
                    )

                    b452_predict_end = time.perf_counter()

                finally:
                    _b453_end(b453_token)
                b452_predict_call_ms = (
                    b452_predict_end - b452_predict_start
                ) * 1000.0

            else:
                self._predictors_invoked = []

                normalized_predictions = (
                    self._normalize_predictions(
                        predictions
                    )
                )

            # ------------------------------------------------
            b452_prediction_end = time.perf_counter()

            # STEP 7 - FINAL M2 ROUTE RECHECK
            # ------------------------------------------------

            # Latency predictions were generated using the
            # earlier M2 state snapshot.
            #
            # Here we refresh only admission conditions:
            #   - edge/cloud availability
            #   - queue capacity
            #   - Cloud outstanding request count
            #   - Cloud telemetry connection
            #
            # We do not run M3 again.

            if (
                route_status is None
                and self.system_monitor is not None
            ):

                latest_status = self._get_route_status()

                observation.route_status = self._as_dict(
                    latest_status,
                    "M2 route_status"
                )

            # ------------------------------------------------
            # STEP 8 - POLICY V2
            # ------------------------------------------------

            # Policy samples perf_counter() after M3 has returned.
            # Thus M3 prediction time is included in elapsed time e_i.

            b452_policy_start = time.perf_counter()

            policy_result = self.policy.decide(

                observation=observation,

                predictions=normalized_predictions
            )

            # ------------------------------------------------
            b452_policy_end = time.perf_counter()

            # STEP 9 - DECISION DEADLINE
            # ------------------------------------------------

            selected_metrics = dict(
                policy_result.get(
                    "selected_metrics",
                    {}
                )
            )

            deadline_context = selected_metrics.get(
                "deadline_context",
                {}
            )

            decision_deadline = selected_metrics.get(
                "deadline_remaining_ms",
                deadline_context.get(
                    "deadline_remaining_ms"
                )
            )

            # ------------------------------------------------
            # STEP 10 - DECISION CONTEXT
            # ------------------------------------------------

            decision_context = {

                "request_size_bytes": (
                    observation.request_size_bytes
                ),

                "deadline_total_ms": (
                    observation.deadline_total_ms
                ),

                "t0_mono": (
                    observation.t0_mono
                ),

                "deadline_at_mono": (
                    observation.deadline_at_mono
                ),

                "m2_state": (
                    observation.system_state_dict
                ),

                "route_status_at_decision": (
                    observation.route_status
                ),

                "predictions": normalized_predictions,
                "m3_skipped_expired": skip_m3,

                "risk_value_unit_config": (
                    self.risk_value_unit
                ),
                "policy_runtime": self._runtime_context(
                    getattr(self, "_predictors_invoked", [])
                ),
            }

            b452_context_end = time.perf_counter()

            # PRO-IDS B4.5.3B - Aggregate predictor timing.
            if b453_profile_data is not None:
                b453_data = b453_profile_data

                b453_models = (
                    "risk_edge_model_ms",
                    "risk_cloud_model_ms",
                    "latency_edge_model_ms",
                    "latency_cloud_model_ms",
                )

                b453_features = (
                    "risk_prepare_ms",
                    "latency_edge_prepare_ms",
                    "latency_cloud_prepare_ms",
                )

                b453_required = (
                    b453_models
                    + b453_features
                    + (
                        "m3_total_ms",
                        "m4_normalization_ms",
                        "risk_cost_conversion_ms",
                        "latency_edge_total_ms",
                        "latency_cloud_total_ms",
                    )
                )

                b453_missing = [
                    key for key in b453_required
                    if key not in b453_data
                ]

                b453_data["profiling_version"] = "B4.5.3B"
                b453_data["missing_fields"] = b453_missing
                b453_data["timing_complete"] = not b453_missing

                if not b453_missing:
                    b453_data["m3_models_ms"] = sum(
                        b453_data[key]
                        for key in b453_models
                    )

                    b453_data["m3_features_ms"] = sum(
                        b453_data[key]
                        for key in b453_features
                    )

                    b453_data["m3_other_ms"] = (
                        b453_data["m3_total_ms"]
                        - b453_data["m3_models_ms"]
                        - b453_data["m3_features_ms"]
                    )

                    b453_data["risk_models_ms"] = (
                        b453_data["risk_edge_model_ms"]
                        + b453_data["risk_cloud_model_ms"]
                    )

                    b453_data["latency_models_ms"] = (
                        b453_data["latency_edge_model_ms"]
                        + b453_data["latency_cloud_model_ms"]
                    )

            decision_context["m3_timing"] = (
                b453_profile_data
            )

            decision_context["m4_timing"] = {
                "m4_timing_version": "B4.5.2",

                "m4_prediction_path": b452_prediction_path,

                "m4_state_access_ms": (
                    b452_state_end - b452_start
                ) * 1000.0,

                "m4_observation_ms": (
                    b452_observation_end - b452_state_end
                ) * 1000.0,

                "m4_admission_ms": (
                    b452_admission_end - b452_observation_end
                ) * 1000.0,

                "m4_prediction_stage_ms": (
                    b452_prediction_end - b452_admission_end
                ) * 1000.0,

                "m4_predict_call_ms": b452_predict_call_ms,

                "m4_route_recheck_ms": (
                    b452_policy_start - b452_prediction_end
                ) * 1000.0,

                "m4_policy_ms": (
                    b452_policy_end - b452_policy_start
                ) * 1000.0,

                "m4_context_ms": (
                    b452_context_end - b452_policy_end
                ) * 1000.0,

                "m4_pre_create_ms": (
                    b452_context_end - b452_start
                ) * 1000.0,

                "m4_policy_start_mono": b452_policy_start,
                "m4_policy_end_mono": b452_policy_end,
            }


            # ------------------------------------------------
            # STEP 11 - RETURN DECISION
            # ------------------------------------------------

            return self._create_decision(

                request_id=request_id,

                action=policy_result["action"],

                reason=policy_result["reason"],

                deadline_ms=decision_deadline,

                state_age_ms=observation.state_age_ms,

                candidates=policy_result.get(
                    "candidates",
                    {}
                ),

                selected_metrics=selected_metrics,

                decision_context=decision_context
            )

        except Exception as exc:

            # Fail closed:
            # Invalid request, unavailable M2 or invalid M3
            # must not be dispatched to an unverified route.

            context = {}

            deadline_remaining = None

            state_age = None

            if observation is not None:

                context = {

                    "deadline_total_ms": (
                        observation.deadline_total_ms
                    ),

                    "t0_mono": (
                        observation.t0_mono
                    ),

                    "deadline_at_mono": (
                        observation.deadline_at_mono
                    ),
                }

                state_age = (
                    observation.state_age_ms
                )

                if observation.deadline_at_mono is not None:

                    deadline_remaining = max(

                        0.0,

                        (
                            observation.deadline_at_mono
                            - time.perf_counter()
                        ) * 1000.0
                    )

            return self._create_decision(

                request_id=request_id,

                action=Action.REJECT,

                reason="m4_decision_error",

                deadline_ms=deadline_remaining,

                state_age_ms=state_age,

                decision_context=context,

                error=(
                    f"{type(exc).__name__}: {exc}"
                )
            )
