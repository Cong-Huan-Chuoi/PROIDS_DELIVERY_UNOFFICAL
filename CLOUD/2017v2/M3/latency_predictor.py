
# -*- coding: utf-8 -*-
"""
M3 - ROUTE-SPECIFIC LATENCY QUANTILE PREDICTOR
PRO-IDS / CICIDS2017v2

M2 NETWORK CONTRACT
-------------------

M2 provides ONE shared network-only RTT:

    rtt_ms = edge_round_trip_ms - cloud_residence_ms

Where:

    edge_round_trip_ms:
        Edge sends complete request body
        -> Edge receives complete response body.

    cloud_residence_ms:
        Cloud receives complete request body
        -> response is ready to send.

    cloud_residence_ms includes:
        - Cloud queue waiting
        - Detector inference
        - Response preparation

Therefore:

    rtt_ms = request upload + response download

Cloud processing is excluded.

LATENCY TARGET
--------------

    latency_dispatch_ms

Measured at Edge from dispatch until Edge receives
the complete result.

It already contains:
    - Network upload
    - Cloud queue waiting
    - Cloud inference
    - Network download
    - Response handling

IMPORTANT:
    RTT is an input feature only.
    Do not add RTT to the predicted latency.

PREDICTION:
    Q_hat_a(p) = max(0, h_a(v) + eta_a)

Paper Eq. (28).

TRAINING:
    M5 observations are collected for OFFLINE retraining.
    This module does not update model weights online.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from M1.request import FlowRequest

import json
import math
import warnings

import joblib
import importlib
import sys
import numpy as np
import pandas as pd



# PRO-IDS B4.5.3A - Predictor timing.
from M3.profiling import (
    profile_start as _b453_profile_start,
    profile_end as _b453_profile_end,
)

class LatencyPredictor:

    TARGET_NAME = "latency_dispatch_ms"

    RTT_SEMANTICS = (
        "edge_round_trip_ms_minus_cloud_residence_ms_network_only"
    )

    TARGET_SEMANTICS = (
        "edge_dispatch_to_complete_result_received"
    )

    MEASURED_RTT_SOURCES = {
        "measured",
        "measured_ema",
    }

    ROUTES = (
        "edge",
        "cloud",
    )

    COMPLETE_STATUSES = {
        "completed",
        "success",
        "completed_late",
        "late_completed",
    }

    # ============================================================
    # INITIALIZATION
    # ============================================================

    def __init__(
        self,
        config: dict[str, Any],
        project_root: str | Path
    ):

        if (
            not isinstance(config, Mapping)
            or "m3" not in config
        ):
            raise ValueError(
                "LatencyPredictor expects the full config "
                "with an 'm3' section."
            )

        self.config = dict(config)

        self.root = (
            Path(project_root)
            .expanduser()
            .resolve()
        )

        self.latency_config = self.config["m3"]["latency"]

        # --------------------------------------------------------
        # MODEL VARIANT
        # --------------------------------------------------------

        self.variant = str(
            self.latency_config.get(
                "variant",
                "blocked"
            )
        ).lower()

        if self.variant not in {
            "blocked",
            "random",
            "blocked_wide",
        }:
            raise ValueError(
                f"Invalid latency variant: {self.variant}"
            )

        # --------------------------------------------------------
        # MODEL SELECTION
        # --------------------------------------------------------

        selection = self.latency_config.get(
            "model_selection",
            {}
        )

        self.mode = str(
            selection.get(
                "mode",
                "balanced"
            )
        ).lower()

        self.ui = bool(
            selection.get(
                "ui",
                False
            )
        )

        if self.mode not in {
            "balanced",
            "precise",
        }:
            raise ValueError(
                f"Invalid latency mode: {self.mode}"
            )

        self.ui_name = (
            "with_ui"
            if self.ui
            else "no_ui"
        )

        self.model_key = (
            f"{self.mode}_{self.ui_name}"
        )

        # --------------------------------------------------------
        # METADATA
        # --------------------------------------------------------

        metadata_cfg = self.latency_config["metadata"]

        self.collect_path = self.resolve(
            metadata_cfg["collection"]
        )

        self.calibration_path = self.resolve(
            metadata_cfg["calibration"]
        )

        self.collect_metadata = self.load_json(
            self.collect_path
        )

        self.calibration = self.load_json(
            self.calibration_path
        )

        self.configuration = self.collect_metadata.get(
            "configuration",
            {}
        )

        # --------------------------------------------------------
        # TARGET VALIDATION
        # --------------------------------------------------------

        self.target_name = str(
            self.configuration.get(
                "target",
                self.TARGET_NAME
            )
        )

        if self.target_name != self.TARGET_NAME:
            raise ValueError(
                f"Latency target mismatch: "
                f"{self.target_name!r}; "
                f"expected {self.TARGET_NAME!r}. "
                "Retrain using dispatch-to-complete-response measurements."
            )

        declared_rtt_semantics = self.configuration.get(
            "rtt_semantics"
        )

        declared_target_semantics = self.configuration.get(
            "target_semantics"
        )

        if declared_rtt_semantics not in (
            None,
            self.RTT_SEMANTICS
        ):
            raise ValueError(
                "Latency model declares incompatible RTT semantics: "
                f"{declared_rtt_semantics!r}. "
                f"Expected {self.RTT_SEMANTICS!r}."
            )

        if declared_target_semantics not in (
            None,
            self.TARGET_SEMANTICS
        ):
            raise ValueError(
                "Latency model declares incompatible target semantics: "
                f"{declared_target_semantics!r}. "
                f"Expected {self.TARGET_SEMANTICS!r}."
            )

        self.rtt_semantics_verified = (
            declared_rtt_semantics == self.RTT_SEMANTICS
        )

        self.target_semantics_verified = (
            declared_target_semantics == self.TARGET_SEMANTICS
        )

        # --------------------------------------------------------
        # STRICT VALIDATION OPTIONS
        # --------------------------------------------------------

        self.require_verified_rtt_semantics = bool(
            self.latency_config.get(
                "require_verified_rtt_semantics",
                False
            )
        )

        self.require_measured_rtt = bool(
            self.latency_config.get(
                "require_measured_rtt",
                False
            )
        )

        self.require_matching_m2_semantics = bool(
            self.latency_config.get(
                "require_matching_m2_semantics",
                True
            )
        )

        self.require_exact_cloud_queue = bool(
            self.latency_config.get(
                "require_exact_cloud_queue",
                False
            )
        )

        if (
            self.require_verified_rtt_semantics
            and not self.rtt_semantics_verified
        ):
            raise ValueError(
                "Latency metadata does not certify the current "
                "M2 network-only RTT semantics. Retraining is required."
            )

        if (
            self.require_verified_rtt_semantics
            and not self.target_semantics_verified
        ):
            raise ValueError(
                "Latency metadata does not certify the "
                "dispatch-to-complete-response target."
            )

        if not self.rtt_semantics_verified:
            warnings.warn(
                "Existing latency metadata does not declare the "
                "current M2 RTT semantics. The model can be loaded "
                "for development/smoke testing, but should be retrained "
                "before final evaluation.",
                RuntimeWarning,
                stacklevel=2
            )

        # --------------------------------------------------------
        # QUANTILE
        # --------------------------------------------------------

        self.p = float(
            self.calibration.get(
                "p",
                float("nan")
            )
        )

        if (
            not np.isfinite(self.p)
            or not 0.0 < self.p < 1.0
        ):
            raise ValueError(
                f"Invalid calibration quantile p={self.p}"
            )

        configured_p = self.latency_config.get(
            "quantile",
            self.p
        )

        if not math.isclose(
            float(configured_p),
            self.p,
            rel_tol=0.0,
            abs_tol=1e-9
        ):
            raise ValueError(
                f"Configured latency quantile {configured_p} "
                f"does not match calibration p={self.p}"
            )

        # The current M4 interface and stored calibration use P95.
        if not math.isclose(
            self.p,
            0.95,
            rel_tol=0.0,
            abs_tol=1e-9
        ):
            raise ValueError(
                "This M3/M4 integration expects P95 latency. "
                f"Received p={self.p}"
            )

        # --------------------------------------------------------
        # FEATURE SCHEMA
        # --------------------------------------------------------

        self.edge_columns = self.get_used_columns(
            "edge"
        )

        self.cloud_columns = self.get_used_columns(
            "cloud"
        )

        # --------------------------------------------------------
        # LOAD MODELS
        # --------------------------------------------------------

        self.models: dict[str, Any] = {
            "edge": None,
            "cloud": None,
        }

        self.eta: dict[str, float] = {}

        self.load_models()

        self.validate_m2_semantics()

        # --------------------------------------------------------
        # OFFLINE TRAINING DATA COLLECTION
        # --------------------------------------------------------

        training_cfg = self.latency_config.get(
            "training_data",
            {}
        ) or {}

        self.training_data_enabled = bool(
            training_cfg.get(
                "enabled",
                False
            )
        )

        self.include_late_completed = bool(
            training_cfg.get(
                "include_late_completed",
                True
            )
        )

        self.training_log_path: Path | None = None

        self.training_log_lock = Lock()

        if self.training_data_enabled:

            default_path = (
                "models/latency/retraining/"
                "latency_observations.jsonl"
            )

            self.training_log_path = self.resolve(
                training_cfg.get(
                    "path",
                    default_path
                )
            )

            self.training_log_path.parent.mkdir(
                parents=True,
                exist_ok=True
            )

    # ============================================================
    # PATH / JSON
    # ============================================================

    def resolve(
        self,
        path: str | Path
    ) -> Path:

        p = Path(path).expanduser()

        if p.is_absolute():
            return p

        return (
            self.root / p
        ).resolve()

    @staticmethod
    def load_json(
        path: Path
    ) -> dict[str, Any]:

        if not path.is_file():
            raise FileNotFoundError(
                f"Metadata file not found: {path}"
            )

        with path.open(
            "r",
            encoding="utf-8"
        ) as f:

            value = json.load(f)

        if not isinstance(value, dict):
            raise ValueError(
                f"Expected JSON object in {path}"
            )

        return value

    # ============================================================
    # FEATURE SCHEMA
    # ============================================================

    def get_used_columns(
        self,
        route: str
    ) -> list[str]:

        route = str(route).lower()

        if route not in self.ROUTES:
            raise ValueError(
                f"Invalid route: {route}"
            )

        if self.ui:

            columns = self.configuration.get(
                f"x_columns_{route}"
            )

        else:

            state_fields = self.configuration.get(
                f"s_t_fields_{route}"
            )

            columns = (
                None
                if state_fields is None
                else list(state_fields) + ["b_i"]
            )

        if not columns:
            raise KeyError(
                f"Missing latency feature schema for {route}"
            )

        columns = list(columns)

        if len(columns) != len(set(columns)):
            raise ValueError(
                f"Duplicate feature names in {route} schema"
            )

        if (
            "rtt_ms" not in columns
            or "b_i" not in columns
        ):
            raise ValueError(
                f"{route} schema must contain rtt_ms and b_i"
            )

        return columns

    # ============================================================
    # MODEL PATH
    # ============================================================

    def get_model_path(
        self,
        route: str
    ) -> Path:

        variants = self.latency_config.get(
            "variants",
            {}
        )

        if self.variant not in variants:
            raise KeyError(
                f"Missing latency model variant: {self.variant}"
            )

        route_config = variants[self.variant].get(
            route,
            {}
        )

        if self.model_key not in route_config:
            raise KeyError(
                f"Missing latency model path for "
                f"{route}/{self.model_key}"
            )

        return self.resolve(
            route_config[self.model_key]
        )

    # ============================================================
    # LOAD MODELS AND CALIBRATION
    # ============================================================

    def load_models(self) -> None:

        for route, columns in (
            ("edge", self.edge_columns),
            ("cloud", self.cloud_columns)
        ):

            model_path = self.get_model_path(
                route
            )

            if not model_path.is_file():
                raise FileNotFoundError(
                    f"Latency model not found: {model_path}"
                )

            # ============================================================
            # LEGACY SKLEARN LOSS MODULE COMPATIBILITY
            # ============================================================
            #
            # Latency models were serialized using sklearn 1.7.2.
            # Their pickle references the legacy module:
            #
            #     _loss.CyPinballLoss
            #
            # In sklearn 1.9.1, the extension module is:
            #
            #     sklearn._loss._loss
            #
            # Register the actual sklearn extension under its legacy
            # module name before calling joblib.load().
            #
            # This is a compatibility bridge, not a replacement model.
            # ============================================================

            try:
                sklearn_loss_extension = importlib.import_module(
                    "sklearn._loss._loss"
                )

                sys.modules.setdefault(
                    "_loss",
                    sklearn_loss_extension
                )

            except ImportError as exc:

                raise RuntimeError(
                    "Cannot load sklearn loss extension "
                    "'sklearn._loss._loss'. "
                    "Cannot deserialize legacy latency model."
                ) from exc

            # Load the original model
            model = joblib.load(
                model_path
            )

            if not hasattr(model, "predict"):
                raise TypeError(
                    f"{route} latency model has no predict()"
                )

            actual_dim = int(
                getattr(
                    model,
                    "n_features_in_",
                    len(columns)
                )
            )

            if actual_dim != len(columns):
                raise ValueError(
                    f"{route} latency model dimension mismatch: "
                    f"model={actual_dim}, schema={len(columns)}"
                )

            model_features = getattr(
                model,
                "feature_names_in_",
                None
            )

            if (
                model_features is not None
                and list(model_features) != columns
            ):
                raise ValueError(
                    f"{route} model feature_names_in_ "
                    "differs from metadata."
                )

            route_calibration = self.calibration.get(
                route,
                {}
            )

            if self.model_key not in route_calibration:
                raise KeyError(
                    f"Missing calibration entry: "
                    f"{route}/{self.model_key}"
                )

            eta = float(
                route_calibration[
                    self.model_key
                ]["eta_ms"]
            )

            if not np.isfinite(eta) or eta < 0:
                raise ValueError(
                    f"Invalid calibration eta for {route}: {eta}"
                )

            self.models[route] = model
            self.eta[route] = eta

        print("[M3] Latency predictors loaded")
        print(f"      Variant : {self.variant}")
        print(f"      Model   : {self.model_key}")
        print(f"      Quantile: {self.p:.3f}")
        print(
            "      RTT metadata: "
            + (
                "verified"
                if self.rtt_semantics_verified
                else "UNVERIFIED"
            )
        )

    # ============================================================
    # CHECK M2 TRAINING / DEPLOYMENT SEMANTICS
    # ============================================================

    def validate_m2_semantics(self) -> None:
        """
        Check that queue and CPU definitions match the profiling
        metadata when those semantics were recorded.
        """

        trained_queue_mode = self.configuration.get(
            "cloud_queue_mode"
        )

        trained_util_source = self.configuration.get(
            "utilization_source"
        )

        m2_cfg = self.config.get(
            "m2",
            {}
        ) or {}

        cloud_cfg = m2_cfg.get(
            "cloud",
            {}
        ) or {}

        util_cfg = m2_cfg.get(
            "utilization",
            {}
        ) or {}

        deploy_queue_mode = cloud_cfg.get(
            "queue_mode",
            "events"
        )

        deploy_util_source = util_cfg.get(
            "source",
            "system_cpu"
        )

        if self.require_matching_m2_semantics:

            if (
                trained_queue_mode not in (None, "unknown")
                and deploy_queue_mode is not None
                and str(trained_queue_mode) != str(deploy_queue_mode)
            ):
                raise ValueError(
                    "Cloud queue semantics changed between "
                    "latency profiling and deployment: "
                    f"trained={trained_queue_mode!r}, "
                    f"deployment={deploy_queue_mode!r}. "
                    "Retraining is required."
                )

            if (
                trained_util_source not in (None, "unknown")
                and deploy_util_source is not None
                and str(trained_util_source) != str(deploy_util_source)
            ):
                raise ValueError(
                    "CPU utilization source changed between "
                    "latency profiling and deployment: "
                    f"trained={trained_util_source!r}, "
                    f"deployment={deploy_util_source!r}. "
                    "Retraining is required."
                )

    # ============================================================
    # INPUT NORMALIZATION
    # ============================================================

    @staticmethod
    def state_to_dict(
        system_state: Any
    ) -> dict[str, Any]:

        if isinstance(system_state, Mapping):
            return dict(system_state)

        if hasattr(system_state, "to_dict"):

            value = system_state.to_dict()

            if isinstance(value, Mapping):
                return dict(value)

        if hasattr(system_state, "__dict__"):
            return dict(vars(system_state))

        raise TypeError(
            "system_state must be M2 SystemState or the full "
            "SystemMonitor.get_state() dictionary."
        )

    @staticmethod
    def flow_to_dict(
        flow_features: Any
    ) -> dict[str, Any]:

        if isinstance(flow_features, Mapping):
            return dict(flow_features)

        # Direct support for M1.FlowRequest.
        if hasattr(flow_features, "feature_dict"):

            value = flow_features.feature_dict

            if isinstance(value, Mapping):
                return dict(value)

        if isinstance(flow_features, pd.Series):
            return flow_features.to_dict()

        if hasattr(flow_features, "to_dict"):

            value = flow_features.to_dict()

            if isinstance(value, Mapping):
                return dict(value)

        raise TypeError(
            "flow_features must be M1 FlowRequest, "
            "named mapping or pandas Series. "
            "Unnamed vectors are not accepted by the latency predictor."
        )

    @staticmethod
    def number(
        value: Any,
        name: str
    ) -> float:

        try:
            result = float(value)

        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Latency feature {name!r} is not numeric: {value!r}"
            ) from exc

        if not np.isfinite(result):
            raise ValueError(
                f"Latency feature {name!r} is NaN or Inf"
            )

        return result

    # ============================================================
    # M2 SHARED NETWORK RTT
    # ============================================================

    def get_route_rtt(
        self,
        route: str,
        state: dict[str, Any]
    ) -> tuple[float, str]:

        if route not in self.ROUTES:
            raise ValueError(
                f"Invalid route: {route}"
            )

        if "rtt_ms" not in state:
            raise ValueError(
                "M2 full state is missing rtt_ms. "
                "Pass SystemMonitor.get_state(), not the reduced "
                "get_latency_features() result."
            )

        value = self.number(
            state["rtt_ms"],
            "rtt_ms"
        )

        if value < 0:
            raise ValueError(
                "M2 rtt_ms must be >= 0"
            )

        source = str(
            state.get(
                "rtt_source",
                "source_unknown"
            )
        )

        if source not in self.MEASURED_RTT_SOURCES:

            message = (
                f"M2 rtt_ms is not measured "
                f"(rtt_source={source!r}). "
                "Config seed/unmeasured RTT is allowed only "
                "for development smoke tests."
            )

            if self.require_measured_rtt:
                raise RuntimeError(message)

            if not getattr(
                self,
                "_rtt_warning_emitted",
                False
            ):

                warnings.warn(
                    message,
                    RuntimeWarning,
                    stacklevel=2
                )

                self._rtt_warning_emitted = True

        # Same M2 RTT for both models.
        return value, source

    # ============================================================
    # FEATURE MAPPING
    # ============================================================

    def _prepare_feature_array(
        self,
        route: str,
        flow_features: Any,
        system_state: Any,
        request_size_bytes: float | None = None,
        *, dtype: Any = np.float32
    ) -> np.ndarray:

        route = str(route).lower()

        if route not in self.ROUTES:
            raise ValueError(
                f"Invalid route: {route}"
            )

        state = self.state_to_dict(
            system_state
        )

        columns = self.edge_columns if route == "edge" else self.cloud_columns
        state_only = all(c in state or c in ("b_i", "rtt_ms")
                         or (c == "n_c" and route == "cloud") for c in columns)
        flow = {} if isinstance(flow_features, FlowRequest) and not self.ui and state_only else self.flow_to_dict(flow_features)

        # --------------------------------------------------------
        # M1 request size
        # --------------------------------------------------------

        if (
            request_size_bytes is None
            and hasattr(flow_features, "request_size_bytes")
        ):
            request_size_bytes = (
                flow_features.request_size_bytes
            )

        if (
            request_size_bytes is None
            and hasattr(flow_features, "b_i")
        ):
            request_size_bytes = (
                flow_features.b_i
            )

        if request_size_bytes is None:
            request_size_bytes = self.configuration.get(
                "b_i_value"
            )

        if request_size_bytes is None:
            raise ValueError(
                "M1 request_size_bytes is missing and "
                "latency metadata has no b_i_value fallback."
            )

        b_i = self.number(
            request_size_bytes,
            "request_size_bytes"
        )

        if b_i <= 0:
            raise ValueError(
                "M1 request_size_bytes must be > 0"
            )

        # --------------------------------------------------------
        # Single RTT from M2
        # --------------------------------------------------------

        rtt_value, _ = self.get_route_rtt(
            route,
            state
        )

        if (
            self.require_exact_cloud_queue
            and bool(state.get("q_c_is_proxy", False))
        ):
            raise RuntimeError(
                "M2 q_c is marked as a proxy, but exact "
                "Cloud queue telemetry is required."
            )

        columns = (
            self.edge_columns
            if route == "edge"
            else self.cloud_columns
        )

        values: dict[str, float] = {}

        for column in columns:

            if column == "b_i":

                values[column] = b_i

            elif column == "rtt_ms":

                # Network-only RTT is input feature only.
                # Never add it to the predicted latency.
                values[column] = rtt_value

            elif (
                column == "n_c"
                and route == "cloud"
            ):

                # Metadata rule:
                # missing/non-finite n_c -> 0.0
                raw = state.get(
                    "n_c",
                    0.0
                )

                try:
                    numeric = float(raw)

                except (TypeError, ValueError):
                    numeric = 0.0

                values[column] = (
                    numeric
                    if np.isfinite(numeric)
                    else 0.0
                )

            elif column in state:

                values[column] = self.number(
                    state[column],
                    column
                )

            elif column in flow:

                values[column] = self.number(
                    flow[column],
                    column
                )

            else:

                raise ValueError(
                    f"Missing latency feature {column!r} "
                    f"for route={route}. "
                    "Check M1 FlowRequest and M2 get_state()."
                )

        X = np.ascontiguousarray([[values[c] for c in columns]], dtype=dtype)

        if not np.isfinite(X).all():
            raise ValueError(
                f"Non-finite latency model input for {route}"
            )

        return X

    # ============================================================
    # PREDICT ONE ROUTE - PAPER EQ. (28)
    # ============================================================

    def prepare_features(self, route: str, flow_features: Any,
                         system_state: Any, request_size_bytes: float | None = None) -> pd.DataFrame:
        """Preserve named float64 features for offline observation collection."""
        X = self._prepare_feature_array(route, flow_features, system_state,
                                        request_size_bytes, dtype=np.float64)
        return pd.DataFrame(X, columns=self.get_used_columns(route))

    def prepare_numpy_features(self, route: str, flow_features: Any,
                               system_state: Any, request_size_bytes: float | None = None) -> np.ndarray:
        return self._prepare_feature_array(route, flow_features, system_state, request_size_bytes)

    def predict_route(
        self,
        route: str,
        flow_features: Any,
        system_state: Any,
        request_size_bytes: float | None = None
    ) -> dict[str, Any]:

        route = str(route).lower()

        if route not in self.ROUTES:
            raise ValueError(
                f"Invalid route: {route}"
            )

        _b453_start_1144 = _b453_profile_start()
        X = self.prepare_numpy_features(route, flow_features, system_state, request_size_bytes)
        _b453_profile_end(f"latency_{route}_prepare_ms", _b453_start_1144)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="X does not have valid feature names, but .* was fitted with feature names", category=UserWarning)
            _b453_start_1147 = _b453_profile_start()
            raw = float(getattr(self, "_b465_adapters", self.models)[route].predict(X)[0])
            _b453_profile_end(f"latency_{route}_model_ms", _b453_start_1147)

        if not np.isfinite(raw):
            raise ValueError(
                f"{route} latency model returned NaN or Inf"
            )

        eta = self.eta[route]

        # Eq. (28):
        # Q_hat_a^(p) = max(0, h_a(v) + eta_a)
        #
        # RTT is already an input feature.
        # The target already contains the entire dispatch-response time.
        # Do NOT add RTT again.

        calibrated = max(
            0.0,
            raw + eta
        )

        state = self.state_to_dict(
            system_state
        )

        return {

            "route": route,

            "raw_latency_ms": raw,

            "eta_ms": eta,

            "latency_p95_ms": calibrated,

            "quantile": self.p,

            "mode": self.mode,

            "ui": self.ui,

            "target_name": self.TARGET_NAME,

            "target_semantics": self.TARGET_SEMANTICS,

            "rtt_ms_feature": float(
                state["rtt_ms"]
            ),

            "rtt_source": str(
                state.get("rtt_source", "source_unknown")
            ),

            "rtt_semantics_verified": (
                self.rtt_semantics_verified
            ),
        }

    # ============================================================
    # PREDICT BOTH ROUTES
    # ============================================================

    def predict(
        self,
        flow_features: Any,
        system_state: Any,
        request_size_bytes: float | None = None
    ) -> dict[str, dict[str, Any]]:

        _b453_start_1216 = _b453_profile_start()
        edge = self.predict_route(
            "edge",
            flow_features,
            system_state,
            request_size_bytes
        )
        _b453_profile_end("latency_edge_total_ms", _b453_start_1216)

        _b453_start_1223 = _b453_profile_start()
        cloud = self.predict_route(
            "cloud",
            flow_features,
            system_state,
            request_size_bytes
        )
        _b453_profile_end("latency_cloud_total_ms", _b453_start_1223)

        return {
            "latency_edge": edge,
            "latency_cloud": cloud,
        }

    # ============================================================
    # M5 -> M3 OFFLINE OBSERVATION COLLECTION
    # ============================================================

    def record_observation(
        self,
        *,
        request_id: str,
        route: str,
        flow_features: Any,
        system_state: Any,
        request_size_bytes: float | None,
        actual_latency_ms: float,
        measurement_complete: bool,
        measurement_scope: str = "dispatch_to_edge_response",
        status: str = "completed",
        response_size_bytes: int | None = None,
        deadline_met: bool | None = None,
        run_id: str | None = None,
        scenario_id: str | None = None,
        dispatch_order: int | None = None,
        dispatch_time_utc: str | None = None,
        extra: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """
        Append one complete M5 observation for later offline retraining.

        Important:
            - Do not use a timed-out/partial measurement as a target.
            - A late but complete response may still be retained.
            - run_id is required for the blocked-by-run split.
            - This method only appends JSONL; it never updates weights.
        """

        if (
            not self.training_data_enabled
            or self.training_log_path is None
        ):
            return {
                "recorded": False,
                "reason": "training_data_collection_disabled"
            }

        route = str(route).lower()

        if route not in self.ROUTES:
            raise ValueError(
                f"Invalid route: {route}"
            )

        if not str(request_id).strip():
            raise ValueError(
                "request_id cannot be empty"
            )

        if not run_id or not str(run_id).strip():
            return {
                "recorded": False,
                "reason": "run_id_required_for_blocked_retraining"
            }

        if measurement_scope != "dispatch_to_edge_response":
            raise ValueError(
                "Latency target must cover the interval from "
                "dispatch at Edge until Edge receives the complete result."
            )

        if not measurement_complete:
            return {
                "recorded": False,
                "reason": "incomplete_or_censored_measurement"
            }

        status_norm = str(
            status
        ).strip().lower()

        if status_norm not in self.COMPLETE_STATUSES:
            return {
                "recorded": False,
                "reason": f"status_not_trainable:{status_norm}"
            }

        if (
            status_norm in {
                "completed_late",
                "late_completed"
            }
            and not self.include_late_completed
        ):
            return {
                "recorded": False,
                "reason": "late_completed_excluded_by_config"
            }

        y = self.number(
            actual_latency_ms,
            "actual_latency_ms"
        )

        if y <= 0:
            raise ValueError(
                "actual_latency_ms must be > 0"
            )

        state = self.state_to_dict(
            system_state
        )

        flow = self.flow_to_dict(
            flow_features
        )

        _rtt, rtt_source = self.get_route_rtt(
            route,
            state
        )

        # No config_seed or unmeasured RTT in retraining data.
        if rtt_source not in self.MEASURED_RTT_SOURCES:
            return {
                "recorded": False,
                "reason": (
                    f"rtt_source_not_measured:{rtt_source}"
                )
            }

        if (
            request_size_bytes is None
            and hasattr(flow_features, "request_size_bytes")
        ):
            request_size_bytes = (
                flow_features.request_size_bytes
            )

        if request_size_bytes is None:
            return {
                "recorded": False,
                "reason": "request_size_bytes_missing"
            }

        # Validate that the observation can be mapped to the active model schema.
        X = self.prepare_features(
            route,
            flow,
            state,
            request_size_bytes
        )

        model_features = {
            key: float(value)
            for key, value in X.iloc[0].to_dict().items()
        }

        # Save all 77 flow features so future with_ui models can be trained.
        raw_flow = {
            str(key): self.number(
                value,
                f"flow_features.{key}"
            )
            for key, value in flow.items()
        }

        # Save numeric M2 fields for reproducibility.
        numeric_state: dict[str, float] = {}

        for key, value in state.items():

            if isinstance(
                value,
                (
                    int,
                    float,
                    np.integer,
                    np.floating
                )
            ) and not isinstance(value, bool):

                number = float(value)

                if np.isfinite(number):
                    numeric_state[str(key)] = number

        m2_cfg = self.config.get(
            "m2",
            {}
        ) or {}

        cloud_cfg = m2_cfg.get(
            "cloud",
            {}
        ) or {}

        util_cfg = m2_cfg.get(
            "utilization",
            {}
        ) or {}

        q_c_is_proxy = state.get(
            "q_c_is_proxy"
        )

        record = {

            "schema_version": 3,

            "observation_time_utc": (
                datetime.now(timezone.utc).isoformat()
            ),

            "dispatch_time_utc": dispatch_time_utc,

            "dispatch_order": dispatch_order,

            "request_id": str(request_id),

            "route": route,

            "run_id": str(run_id),

            "scenario_id": str(
                scenario_id or "unspecified"
            ),

            "status": status_norm,

            "deadline_met": deadline_met,

            "measurement_complete": True,

            "measurement_scope": measurement_scope,

            "target_name": self.TARGET_NAME,

            "target_semantics": self.TARGET_SEMANTICS,

            "rtt_semantics": self.RTT_SEMANTICS,

            "actual_latency_ms": y,

            "request_size_bytes": self.number(
                request_size_bytes,
                "request_size_bytes"
            ),

            "response_size_bytes": response_size_bytes,

            "rtt_source": rtt_source,

            "q_c_is_proxy": q_c_is_proxy,

            "m2_semantics": {

                # Defaults match the current SystemMonitor.
                "cloud_queue_mode": cloud_cfg.get(
                    "queue_mode",
                    "events"
                ),

                "utilization_source": util_cfg.get(
                    "source",
                    "system_cpu"
                ),
            },

            "model_features_current_config": model_features,

            "flow_features": raw_flow,

            "system_state": numeric_state,

            "extra": extra or {},
        }

        # --------------------------------------------------------
        # Thread-safe JSONL append
        # --------------------------------------------------------

        with self.training_log_lock:

            with self.training_log_path.open(
                "a",
                encoding="utf-8"
            ) as f:

                f.write(
                    json.dumps(
                        record,
                        ensure_ascii=False,
                        allow_nan=False
                    ) + "\n"
                )

        return {
            "recorded": True,
            "path": str(self.training_log_path),
            "route": route,
            "target_name": self.TARGET_NAME,
            "actual_latency_ms": y,
        }

# PRO-IDS B4.6.5B: optional route adapters.
