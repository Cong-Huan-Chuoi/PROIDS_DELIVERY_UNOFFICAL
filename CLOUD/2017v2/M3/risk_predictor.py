
# -*- coding: utf-8 -*-
"""
M3 - RISK PREDICTOR
PRO-IDS / CICIDS2017v2

Edge:
    AD1v2 INT7 risk predictor

Cloud:
    AD1v2 FP32 risk predictor

Input:
    77 CICIDS2017v2 flow features

Output:
    risk_edge
    risk_cloud

Risk output convention:
    risk_edge and risk_cloud are in ORIGINAL COST UNITS.

If the training target was cost / C_MAX, this class converts
the normalized model output back to cost units.

M4 Eq. (32) then divides by C_MAX exactly once.
"""

from __future__ import annotations

import json
import warnings
from M1.request import FlowRequest
from M1.schema import FEATURE_COLUMNS
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd



# PRO-IDS B4.5.3A - Predictor timing.
from M3.profiling import (
    profile_start as _b453_profile_start,
    profile_end as _b453_profile_end,
)

class RiskPredictor:

    # ============================================================
    # INITIALIZATION
    # ============================================================

    def __init__(
        self,
        config: dict[str, Any],
        project_root: str | Path
    ):

        self.config = config

        self.root = (
            Path(project_root)
            .expanduser()
            .resolve()
        )

        self.risk_config = config["m3"]["risk"]

        self.metadata_path = self.resolve(
            self.risk_config["metadata"]
        )

        self.edge_model_path = self.resolve(
            self.risk_config["edge"]["model"]
        )

        self.cloud_model_path = self.resolve(
            self.risk_config["cloud"]["model"]
        )

        # --------------------------------------------------------
        # LOAD METADATA
        # --------------------------------------------------------

        self.metadata = self.load_json(
            self.metadata_path
        )

        metadata_cfg = self.metadata.get(
            "configuration",
            {}
        )

        self.feature_columns = list(
            metadata_cfg.get(
                "feature_columns",
                []
            )
        )

        self.feature_dim = len(
            self.feature_columns
        )

        if self.feature_dim != 77:
            raise ValueError(
                "Risk Predictor metadata must declare "
                f"exactly 77 features, got {self.feature_dim}"
            )

        if len(set(self.feature_columns)) != self.feature_dim:
            raise ValueError(
                "Risk Predictor metadata contains duplicate "
                "feature names."
            )

        # --------------------------------------------------------
        # COST CONFIGURATION
        # --------------------------------------------------------

        self.cost_config = (
            self.risk_config.get("cost", {}) or {}
        )

        self.c_fn = float(
            metadata_cfg.get("C_FN", 0.0)
        )

        self.c_fp = float(
            metadata_cfg.get("C_FP", 0.0)
        )

        self.c_max = float(
            metadata_cfg.get(
                "C_MAX",
                metadata_cfg.get("c_max", 0.0)
            )
        )

        if (
            not np.isfinite(self.c_max)
            or self.c_max <= 0
        ):
            raise ValueError(
                "Risk metadata must contain a finite "
                "positive C_MAX."
            )

        configured_cmax = self.risk_config.get(
            "c_max",
            self.risk_config.get(
                "C_MAX",
                self.cost_config.get("C_MAX")
            )
        )

        if configured_cmax is not None:

            if not np.isclose(
                float(configured_cmax),
                self.c_max,
                rtol=0.0,
                atol=1e-9
            ):
                raise ValueError(
                    "Risk C_MAX mismatch: "
                    f"config={configured_cmax}, "
                    f"metadata={self.c_max}. "
                    "Use the same C_MAX in M3 and M4."
                )

        # Validate C_FN and C_FP when they are declared.
        for name, metadata_value in (
            ("C_FN", self.c_fn),
            ("C_FP", self.c_fp)
        ):

            configured_value = self.cost_config.get(
                name
            )

            if configured_value is not None:

                if not np.isclose(
                    float(configured_value),
                    metadata_value,
                    rtol=0.0,
                    atol=1e-9
                ):
                    raise ValueError(
                        f"Risk {name} mismatch: "
                        f"config={configured_value}, "
                        f"metadata={metadata_value}. "
                        "Retrain the Risk Predictor or restore "
                        "the matching cost configuration."
                    )

        # --------------------------------------------------------
        # TARGET NORMALIZATION
        # --------------------------------------------------------

        normalization = str(
            metadata_cfg.get(
                "risk_target_normalization",
                ""
            )
        ).strip().lower().replace(" ", "")

        if normalization in {
            "cost/c_max",
            "cost/cmax",
            "normalized_cost"
        }:

            self.output_is_normalized = True

        elif normalization in {
            "cost",
            "raw_cost"
        }:

            self.output_is_normalized = False

        else:

            raise ValueError(
                "Unsupported risk_target_normalization: "
                f"{normalization!r}. "
                "Expected 'cost / C_MAX' or 'cost'."
            )

        # --------------------------------------------------------
        # LOAD MODELS
        # --------------------------------------------------------

        self.edge_model = None
        self.cloud_model = None

        self.load_models()

    # ============================================================
    # PATH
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

    # ============================================================
    # JSON
    # ============================================================

    @staticmethod
    def load_json(
        path: Path
    ) -> dict[str, Any]:

        if not path.is_file():
            raise FileNotFoundError(
                f"Risk metadata not found: {path}"
            )

        with path.open(
            "r",
            encoding="utf-8"
        ) as f:

            value = json.load(f)

        if not isinstance(value, dict):
            raise ValueError(
                f"Expected JSON object: {path}"
            )

        return value

    # ============================================================
    # LOAD MODELS
    # ============================================================

    def load_models(self) -> None:

        for path in (
            self.edge_model_path,
            self.cloud_model_path
        ):

            if not path.is_file():
                raise FileNotFoundError(
                    f"Risk model not found: {path}"
                )

        self.edge_model = joblib.load(
            self.edge_model_path
        )

        self.cloud_model = joblib.load(
            self.cloud_model_path
        )

        for route, model in (
            ("edge", self.edge_model),
            ("cloud", self.cloud_model)
        ):

            if not hasattr(model, "predict"):
                raise TypeError(
                    f"{route} risk model has no predict() method"
                )

            actual_dim = getattr(
                model,
                "n_features_in_",
                self.feature_dim
            )

            if int(actual_dim) != self.feature_dim:
                raise ValueError(
                    f"{route} risk model feature mismatch: "
                    f"model={actual_dim}, "
                    f"metadata={self.feature_dim}"
                )

            model_features = getattr(
                model,
                "feature_names_in_",
                None
            )

            if (
                model_features is not None
                and list(model_features) != self.feature_columns
            ):
                raise ValueError(
                    f"{route} model feature_names_in_ "
                    "differs from risk metadata."
                )

        print("[M3] Risk Predictors loaded")
        print(f"      Edge model : {self.edge_model_path}")
        print(f"      Cloud model: {self.cloud_model_path}")
        print(f"      C_MAX      : {self.c_max:g}")

        print(
            "      Model output: "
            + (
                "normalized cost -> converted to cost units"
                if self.output_is_normalized
                else "raw cost"
            )
        )

    # ============================================================
    # FEATURE INPUT NORMALIZATION
    # ============================================================

    @staticmethod
    def _to_feature_mapping(
        features: Any
    ):

        if isinstance(features, Mapping):
            return features

        if hasattr(features, "feature_dict"):

            value = features.feature_dict

            if isinstance(value, Mapping):
                return value

        if isinstance(features, pd.Series):
            return features.to_dict()

        if hasattr(features, "to_dict"):

            value = features.to_dict()

            if isinstance(value, Mapping):
                return value

        return None

    # ============================================================
    # FEATURE PREPARATION
    # ============================================================

    def prepare_features(
        self,
        features: Any
    ) -> pd.DataFrame:

        mapping = self._to_feature_mapping(
            features
        )

        if mapping is not None:

            missing = [
                name
                for name in self.feature_columns
                if name not in mapping
            ]

            if missing:
                raise ValueError(
                    "Missing flow features for Risk Predictor: "
                    f"{missing}"
                )

            values = [
                mapping[name]
                for name in self.feature_columns
            ]

        else:

            values = np.asarray(
                features,
                dtype=np.float64
            ).reshape(-1).tolist()

        if len(values) != self.feature_dim:
            raise ValueError(
                f"Risk Predictor expects {self.feature_dim} "
                f"features, got {len(values)}"
            )

        array = np.asarray(
            values,
            dtype=np.float64
        )

        if not np.isfinite(array).all():
            raise ValueError(
                "Risk Predictor input contains NaN or Inf"
            )

        return pd.DataFrame(
            [array],
            columns=self.feature_columns,
            dtype=np.float64
        )

    # ============================================================
    # CONVERT MODEL OUTPUT TO COST UNITS
    # ============================================================

    def _to_cost(
        self,
        prediction: Any,
        route: str
    ) -> tuple[float, float]:

        value = float(prediction)

        if not np.isfinite(value):
            raise ValueError(
                f"{route} risk model returned NaN or Inf"
            )

        if self.output_is_normalized:

            normalized = float(
                np.clip(value, 0.0, 1.0)
            )

            cost = (
                normalized * self.c_max
            )

        else:

            cost = float(
                np.clip(
                    value,
                    0.0,
                    self.c_max
                )
            )

            normalized = (
                cost / self.c_max
            )

        return cost, normalized

    # ============================================================
    # PREDICT
    # ============================================================

    def prepare_numpy_features(self, features: Any) -> np.ndarray:
        if isinstance(features, FlowRequest):
            if self.feature_columns != list(FEATURE_COLUMNS):
                raise ValueError("M1 and risk metadata feature order differ")
            array = np.asarray(features.x, dtype=np.float32)
        else:
            mapping = self._to_feature_mapping(features)
            if mapping is not None:
                missing = [c for c in self.feature_columns if c not in mapping]
                if missing:
                    raise ValueError(f"Missing flow features: {missing}")
                array = np.asarray([mapping[c] for c in self.feature_columns], dtype=np.float32)
            else:
                array = np.asarray(features, dtype=np.float32).reshape(-1)
        if array.shape != (self.feature_dim,) or not np.isfinite(array).all():
            raise ValueError("Invalid risk feature shape or non-finite input")
        return np.ascontiguousarray(array).reshape(1, self.feature_dim)

    def predict(
        self,
        features: Any
    ) -> dict[str, float]:

        _b453_start_522 = _b453_profile_start()
        X = self.prepare_numpy_features(features)
        _b453_profile_end("risk_prepare_ms", _b453_start_522)
        # Named schemas were checked at model load; sklearn validation remains enabled.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="X does not have valid feature names, but .* was fitted with feature names", category=UserWarning)
            _b453_start_526 = _b453_profile_start()
            edge_raw = getattr(self, "_b465_edge_adapter", self.edge_model).predict(X)[0]
            _b453_profile_end("risk_edge_model_ms", _b453_start_526)
            _b453_start_527 = _b453_profile_start()
            cloud_raw = getattr(self, "_b465_cloud_adapter", self.cloud_model).predict(X)[0]
            _b453_profile_end("risk_cloud_model_ms", _b453_start_527)

        _b453_start_529 = _b453_profile_start()
        edge_cost, edge_normalized = self._to_cost(
            edge_raw,
            "edge"
        )

        cloud_cost, cloud_normalized = self._to_cost(
            cloud_raw,
            "cloud"
        )
        _b453_profile_end("risk_cost_conversion_ms", _b453_start_529)

        return {

            # Original cost units for Eq. (32).
            "risk_edge": edge_cost,

            "risk_cloud": cloud_cost,

            # Diagnostic normalized values.
            "risk_edge_normalized": edge_normalized,

            "risk_cloud_normalized": cloud_normalized,

            "risk_c_max": self.c_max,
        }

# PRO-IDS B4.6.5B: optional inference adapters.
