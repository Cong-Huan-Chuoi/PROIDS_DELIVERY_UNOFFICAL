from __future__ import annotations
from pathlib import Path
from typing import Any
import numpy as np
import joblib
FEATURE_COLUMNS = tuple(range(77))

class EdgeINT7Detector:
    """NumPy inference using INT7 quantized weights dequantized to FP32."""

    def __init__(self, model_path: str | Path):
        self.model_path = Path(model_path).expanduser().resolve()
        if not self.model_path.is_file():
            raise FileNotFoundError(f"Edge INT7 detector not found: {self.model_path}")

        self.weights: list[np.ndarray] = []
        self.biases: list[np.ndarray] = []

        with np.load(self.model_path, allow_pickle=False) as data:
            self.bits = int(np.asarray(data["bits"]).reshape(-1)[0])
            self.qmin = int(np.asarray(data["qmin"]).reshape(-1)[0])
            self.qmax = int(np.asarray(data["qmax"]).reshape(-1)[0])
            self.n_features = int(np.asarray(data["n_features"]).reshape(-1)[0])
            self.hidden_layer_sizes = tuple(
                int(v) for v in np.asarray(data["hidden_layer_sizes"]).reshape(-1)
            )
            self.activation = str(np.asarray(data["activation"]).reshape(-1)[0]).lower()
            self.output_activation = str(
                np.asarray(data["output_activation"]).reshape(-1)[0]
            ).lower()

            layer = 0
            while f"weight_{layer}_int_values" in data:
                q_weight = np.asarray(
                    data[f"weight_{layer}_int_values"], dtype=np.float32
                )
                scale = float(np.asarray(data[f"weight_{layer}_scale"]).reshape(-1)[0])
                bias = np.asarray(data[f"bias_{layer}_fp32"], dtype=np.float32)
                weight = q_weight * scale
                if weight.ndim != 2 or bias.ndim != 1 or weight.shape[1] != bias.size:
                    raise ValueError(f"Invalid INT7 layer {layer}: W={weight.shape}, b={bias.shape}")
                self.weights.append(weight)
                self.biases.append(bias)
                layer += 1

        if self.n_features != len(FEATURE_COLUMNS):
            raise ValueError(
                f"Edge detector expects {self.n_features} features; M1 emits {len(FEATURE_COLUMNS)}"
            )
        if not self.weights or self.weights[0].shape[0] != self.n_features:
            raise ValueError("INT7 detector has no valid input layer")

    @staticmethod
    def _sigmoid(value: np.ndarray) -> np.ndarray:
        value = np.clip(value, -60.0, 60.0)
        return 1.0 / (1.0 + np.exp(-value))

    def predict_proba_one(self, features: Any) -> float:
        a = np.asarray(features, dtype=np.float32).reshape(-1)
        if a.size != self.n_features:
            raise ValueError(f"Expected {self.n_features} features, received {a.size}")
        if not np.isfinite(a).all():
            raise ValueError("Edge detector input contains NaN/Inf")

        for index, (weight, bias) in enumerate(zip(self.weights, self.biases)):
            a = np.matmul(a, weight) + bias
            if index < len(self.weights) - 1:
                if self.activation == "relu":
                    a = np.maximum(a, 0.0)
                elif self.activation == "tanh":
                    a = np.tanh(a)
                elif self.activation in {"logistic", "sigmoid"}:
                    a = self._sigmoid(a)
                else:
                    raise ValueError(f"Unsupported hidden activation: {self.activation}")
            elif self.output_activation in {"logistic", "sigmoid"}:
                a = self._sigmoid(a)
            elif self.output_activation != "identity":
                raise ValueError(f"Unsupported output activation: {self.output_activation}")

        probability = float(np.asarray(a).reshape(-1)[0])
        if self.output_activation == "identity":
            probability = float(self._sigmoid(np.asarray([probability]))[0])
        return min(1.0, max(0.0, probability))

    def predict_one(self, features: Any) -> int:
        return int(self.predict_proba_one(features) >= 0.5)


class CloudFP32Detector:
    """Scikit-learn detector used by the Cloud execution service."""

    def __init__(self, model_path: str | Path):
        self.model_path = Path(model_path).expanduser().resolve()
        if not self.model_path.is_file():
            raise FileNotFoundError(f"Cloud FP32 detector not found: {self.model_path}")
        self.model = joblib.load(self.model_path)
        expected = int(getattr(self.model, "n_features_in_", len(FEATURE_COLUMNS)))
        if expected != len(FEATURE_COLUMNS):
            raise ValueError(
                f"Cloud detector expects {expected} features; M1 emits {len(FEATURE_COLUMNS)}"
            )

        self.classes = np.asarray(getattr(self.model, "classes_", [0, 1]))
        pos = np.flatnonzero(self.classes == 1)
        self.positive_index = int(pos[0]) if len(pos) == 1 else None

    def predict_proba_one(self, features: Any) -> float:
        x = np.asarray(features, dtype=np.float32).reshape(1, -1)
        if x.shape[1] != len(FEATURE_COLUMNS):
            raise ValueError(f"Expected {len(FEATURE_COLUMNS)} Cloud features, got {x.shape[1]}")
        if hasattr(self.model, "predict_proba") and self.positive_index is not None:
            return float(self.model.predict_proba(x)[0, self.positive_index])
        return float(self.model.predict(x)[0] == 1)

    def predict_one(self, features: Any) -> int:
        return int(self.predict_proba_one(features) >= 0.5)


