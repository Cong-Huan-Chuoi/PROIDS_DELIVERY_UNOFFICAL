
# -*- coding: utf-8 -*-
"""
M3 - PREDICTOR MANAGER
PRO-IDS / CICIDS2017v2

Responsibilities:
    - Load Risk Predictor.
    - Load Latency Predictor.
    - Accept M1.FlowRequest.
    - Accept full M2 SystemMonitor.get_state() snapshot.
    - Return predictions using the existing M4 interface.
    - Forward M5 measurements to the offline latency collector.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from M1.request import FlowRequest

from .risk_predictor import RiskPredictor
from .latency_predictor import LatencyPredictor


class PredictorManager:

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
                "PredictorManager expects the full config "
                "with an 'm3' section."
            )

        self.config = dict(config)

        self.root = (
            Path(project_root)
            .expanduser()
            .resolve()
        )

        m3_config = self.config["m3"]

        if not bool(
            m3_config.get("enabled", True)
        ):
            raise ValueError(
                "M3 is disabled in config.yaml"
            )

        self.risk_predictor = None
        self.latency_predictor = None

        # --------------------------------------------------------
        # RISK
        # --------------------------------------------------------

        risk_cfg = m3_config.get(
            "risk",
            {}
        ) or {}

        if bool(
            risk_cfg.get("enabled", True)
        ):

            self.risk_predictor = RiskPredictor(
                config=self.config,
                project_root=self.root
            )

        # --------------------------------------------------------
        # LATENCY
        # --------------------------------------------------------

        latency_cfg = m3_config.get(
            "latency",
            {}
        ) or {}

        if bool(
            latency_cfg.get("enabled", True)
        ):

            self.latency_predictor = LatencyPredictor(
                config=self.config,
                project_root=self.root
            )

        if (
            self.risk_predictor is None
            and self.latency_predictor is None
        ):
            raise ValueError(
                "M3 must enable at least one predictor."
            )


        # PRO-IDS B4.6.5B: inference mode and adapters.
        from .fast_inference import (
            FastInferenceAdapter,
            get_inference_mode,
        )

        self.inference_mode = get_inference_mode()
        self.inference_adapters = {}

        if self.risk_predictor is not None:

            for route in ("edge", "cloud"):

                name = f"risk_{route}"

                model = getattr(
                    self.risk_predictor,
                    f"{route}_model",
                )

                adapter = FastInferenceAdapter(
                    name=name,
                    model=model,
                    mode=self.inference_mode,
                )

                self.inference_adapters[name] = adapter

                setattr(
                    self.risk_predictor,
                    f"_b465_{route}_adapter",
                    adapter,
                )

        if self.latency_predictor is not None:

            route_adapters = {}

            for route in ("edge", "cloud"):

                name = f"latency_{route}"

                model = self.latency_predictor.models[route]

                adapter = FastInferenceAdapter(
                    name=name,
                    model=model,
                    mode=self.inference_mode,
                )

                self.inference_adapters[name] = adapter
                route_adapters[route] = adapter

            self.latency_predictor._b465_adapters = (
                route_adapters
            )

        print(
            "[M3] Requested inference mode:",
            self.inference_mode,
        )

        for name, adapter in self.inference_adapters.items():

            print(
                f"[M3] {name}: "
                f"effective={adapter.effective_mode}, "
                f"startup_validated={adapter.startup_validated}"
            )

            if adapter.fallback_count:

                print(
                    f"[M3] WARNING: {name} fallback: "
                    f"{adapter.fallback_reason}",
                    flush=True,
                )

        print("[M3] PredictorManager initialized")

    def inference_summary(self):
        """Return JSON-compatible inference mode and counters."""

        from .fast_inference import ADAPTER_VERSION

        items = {
            name: adapter.summary()
            for name, adapter
            in self.inference_adapters.items()
        }

        effective_modes = {
            item["effective_mode"]
            for item in items.values()
        }

        if len(effective_modes) == 1:
            effective = next(iter(effective_modes))
        elif effective_modes:
            effective = "mixed"
        else:
            effective = "disabled"

        return {
            "integration_version": "B4.6.5B",
            "adapter_version": ADAPTER_VERSION,
            "requested_mode": self.inference_mode,
            "effective_mode": effective,
            "model_count": len(items),
            "fast_model_count": sum(
                item["effective_mode"] == "fast"
                for item in items.values()
            ),
            "original_model_count": sum(
                item["effective_mode"] == "original"
                for item in items.values()
            ),
            "fast_calls": sum(
                item["fast_calls"]
                for item in items.values()
            ),
            "original_calls": sum(
                item["original_calls"]
                for item in items.values()
            ),
            "fallback_count": sum(
                item["fallback_count"]
                for item in items.values()
            ),
            "startup_fallbacks": sum(
                item["startup_fallbacks"]
                for item in items.values()
            ),
            "runtime_fallbacks": sum(
                item["runtime_fallbacks"]
                for item in items.values()
            ),
            "invalid_inputs": sum(
                item["invalid_inputs"]
                for item in items.values()
            ),
            "models": items,
        }

    # ============================================================
    # LOAD FROM YAML
    # ============================================================

    @classmethod
    def from_yaml(
        cls,
        config_path: str | Path,
        project_root: str | Path | None = None
    ) -> "PredictorManager":

        config_file = (
            Path(config_path)
            .expanduser()
            .resolve()
        )

        if not config_file.is_file():
            raise FileNotFoundError(
                config_file
            )

        with config_file.open(
            "r",
            encoding="utf-8"
        ) as f:

            config = yaml.safe_load(f) or {}

        root = (
            Path(project_root).expanduser().resolve()
            if project_root is not None
            else config_file.parent
        )

        return cls(
            config=config,
            project_root=root
        )

    # ============================================================
    # NORMALIZE FLOW FEATURES
    # ============================================================

    def get_feature_dict(
        self,
        features: Any
    ) -> dict[str, Any]:
        """
        Supported inputs:

            1. M1.FlowRequest
            2. Named dictionary
            3. Pandas Series
            4. Object implementing feature_dict/to_dict
            5. Raw vector of 77 values, only when RiskPredictor
               provides the canonical feature schema.
        """

        if isinstance(features, Mapping):
            return dict(features)

        # Direct M1 FlowRequest support.
        if hasattr(features, "feature_dict"):

            value = features.feature_dict

            if isinstance(value, Mapping):
                return dict(value)

        if hasattr(features, "to_dict"):

            value = features.to_dict()

            if isinstance(value, Mapping):
                return dict(value)

        if self.risk_predictor is None:
            raise TypeError(
                "Cannot map an unnamed flow vector because "
                "RiskPredictor is disabled. Pass M1.FlowRequest "
                "or a named dictionary."
            )

        values = list(features)

        columns = (
            self.risk_predictor.feature_columns
        )

        if len(values) != len(columns):
            raise ValueError(
                f"Expected {len(columns)} flow features, "
                f"received {len(values)}"
            )

        return dict(
            zip(columns, values)
        )

    # ============================================================
    # REQUEST SIZE
    # ============================================================

    @staticmethod
    def get_request_size_bytes(
        flow_features: Any,
        request_size_bytes: float | None
    ) -> float | None:

        if request_size_bytes is not None:
            return float(request_size_bytes)

        if hasattr(
            flow_features,
            "request_size_bytes"
        ):
            return float(
                flow_features.request_size_bytes
            )

        if hasattr(flow_features, "b_i"):
            return float(
                flow_features.b_i
            )

        return None

    # ============================================================
    # PREDICT
    # ============================================================

    def predict(
        self,
        flow_features: Any,
        system_state: Any,
        request_size_bytes: float | None = None
    ) -> dict[str, Any]:
        """
        Output contract for M4:

        {
            "risk_edge": cost,
            "risk_cloud": cost,

            "latency_edge": {
                "raw_latency_ms": ...,
                "eta_ms": ...,
                "latency_p95_ms": ...
            },

            "latency_cloud": {
                ...
            }
        }
        """

        predictor_input = (flow_features if isinstance(flow_features, FlowRequest)
                           else self.get_feature_dict(flow_features))

        request_bytes = self.get_request_size_bytes(
            flow_features,
            request_size_bytes
        )

        result: dict[str, Any] = {}

        # --------------------------------------------------------
        # RISK PREDICTION
        # --------------------------------------------------------

        if self.risk_predictor is not None:

            risk_result = self.risk_predictor.predict(
                predictor_input
            )

            result.update(
                risk_result
            )

        # --------------------------------------------------------
        # LATENCY PREDICTION
        # --------------------------------------------------------

        if self.latency_predictor is not None:

            if system_state is None:
                raise ValueError(
                    "M2 full SystemMonitor.get_state() "
                    "snapshot is required for latency prediction."
                )

            latency_result = self.latency_predictor.predict(
                flow_features=predictor_input,
                system_state=system_state,
                request_size_bytes=request_bytes
            )

            result.update(
                latency_result
            )

        return result

    # ============================================================
    # M5 -> M3 OFFLINE FEEDBACK
    # ============================================================

    def record_latency_observation(
        self,
        **kwargs
    ) -> dict[str, Any]:
        """
        Forward a completed M5 observation to LatencyPredictor.

        This method appends training data only.
        It does NOT update model weights online.
        """

        if self.latency_predictor is None:
            return {
                "recorded": False,
                "reason": "latency_predictor_disabled"
            }

        payload = dict(kwargs)

        if "flow_features" in payload:
            payload["flow_features"] = self.get_feature_dict(
                payload["flow_features"]
            )

        return self.latency_predictor.record_observation(
            **payload
        )
