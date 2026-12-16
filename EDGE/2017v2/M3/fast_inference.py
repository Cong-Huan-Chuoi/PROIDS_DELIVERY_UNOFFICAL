"""
PRO-IDS B4.6.5A
Sequential GradientBoostingRegressor inference adapter.

The default mode is original.
Fast inference is opt-in and uses the verified sklearn runtime.
"""

from __future__ import annotations

import os

import numpy as np
import sklearn

from sklearn.dummy import DummyRegressor
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.utils.validation import check_is_fitted


ADAPTER_VERSION = "B4.6.5A"

VERIFIED_SKLEARN_VERSIONS = frozenset({
    "1.9.1",
})

SUPPORTED_MODES = frozenset({
    "original",
    "fast",
    "strict_fast",
})

MODEL_SPECS = {
    "risk_edge": (77, 300, "squared_error"),
    "risk_cloud": (77, 300, "squared_error"),
    "latency_edge": (11, 200, "quantile"),
    "latency_cloud": (12, 200, "quantile"),
}


class CompatibilityError(RuntimeError):
    """Fast inference is incompatible with this estimator."""


class FastInferenceError(RuntimeError):
    """Fast inference failed during execution."""


class InputValidationError(ValueError):
    """The prepared model input violates the M3 contract."""


def get_inference_mode():

    mode = os.environ.get(
        "PROIDS_M3_INFERENCE_MODE",
        "original",
    ).strip().lower()

    if mode not in SUPPORTED_MODES:
        raise ValueError(
            f"Invalid PROIDS_M3_INFERENCE_MODE={mode!r}. "
            f"Expected one of {sorted(SUPPORTED_MODES)}"
        )

    return mode


def resolve_kernel():

    raw_predict = getattr(
        GradientBoostingRegressor,
        "_raw_predict",
        None,
    )

    namespace = getattr(
        raw_predict,
        "__globals__",
        {},
    )

    return namespace.get("predict_stages")


class FastInferenceAdapter:

    def __init__(
        self,
        name,
        model,
        mode=None,
    ):

        if name not in MODEL_SPECS:
            raise ValueError(
                f"Unknown model name: {name}"
            )

        if mode is None:
            mode = get_inference_mode()

        if mode not in SUPPORTED_MODES:
            raise ValueError(
                f"Unsupported inference mode: {mode}"
            )

        self.name = name
        self.model = model

        self.mode = mode
        self.effective_mode = "original"

        (
            self.dimension,
            self.expected_trees,
            self.expected_loss,
        ) = MODEL_SPECS[name]

        self.kernel = None
        self.initial = None
        self.initial_value = None

        self.fast_calls = 0
        self.original_calls = 0
        self.invalid_inputs = 0

        self.startup_validated = False

        self.fallback_count = 0
        self.startup_fallbacks = 0
        self.runtime_fallbacks = 0
        self.fallback_reason = None

        if mode == "original":
            return

        check_is_fitted(model)

        try:
            self.kernel = resolve_kernel()

            self._check_compatibility()
            self._prepare_cache()
            self._startup_equivalence()

            self.startup_validated = True
            self.effective_mode = "fast"

        except Exception as exc:

            if mode == "strict_fast":
                raise CompatibilityError(
                    f"{name} fast startup failed: {exc}"
                ) from exc

            self._verify_original_available()

            self._fallback(
                "startup",
                exc,
            )

    def _check_compatibility(self):

        model = self.model

        if (
            sklearn.__version__
            not in VERIFIED_SKLEARN_VERSIONS
        ):
            raise CompatibilityError(
                f"Unverified sklearn version "
                f"{sklearn.__version__}"
            )

        if type(model) is not GradientBoostingRegressor:
            raise CompatibilityError(
                "Unsupported estimator class"
            )

        if not callable(self.kernel):
            raise CompatibilityError(
                "predict_stages unavailable"
            )

        if type(model.init_) is not DummyRegressor:
            raise CompatibilityError(
                "Unsupported initial estimator"
            )

        if model.init_.strategy not in (
            "mean",
            "quantile",
        ):
            raise CompatibilityError(
                "Unsupported initial strategy"
            )

        if (
            type(model._loss.link).__name__
            != "IdentityLink"
        ):
            raise CompatibilityError(
                "Unsupported loss link"
            )

        if model.n_features_in_ != self.dimension:
            raise CompatibilityError(
                "Feature dimension mismatch"
            )

        if model.n_estimators_ != self.expected_trees:
            raise CompatibilityError(
                "Estimator count mismatch"
            )

        if model.estimators_.shape != (
            self.expected_trees,
            1,
        ):
            raise CompatibilityError(
                "Unexpected estimator layout"
            )

        if model.n_trees_per_iteration_ != 1:
            raise CompatibilityError(
                "Unsupported tree output count"
            )

        if model.loss != self.expected_loss:
            raise CompatibilityError(
                "Unexpected loss function"
            )

        if self.expected_loss == "quantile":

            if not np.isclose(model.alpha, 0.95):
                raise CompatibilityError(
                    "Unexpected latency quantile"
                )

        if not (
            np.isfinite(model.learning_rate)
            and model.learning_rate > 0
        ):
            raise CompatibilityError(
                "Invalid learning rate"
            )

    def _prepare_cache(self):

        probe = np.zeros(
            (1, self.dimension),
            dtype=np.float32,
        )

        initial = self.model._raw_predict_init(
            probe
        )

        if initial.shape != (1, 1):
            raise CompatibilityError(
                "Initial prediction shape mismatch"
            )

        if initial.dtype != np.float64:
            raise CompatibilityError(
                "Initial prediction dtype mismatch"
            )

        if not np.isfinite(initial).all():
            raise CompatibilityError(
                "Non-finite initial prediction"
            )

        self.initial = np.array(
            initial,
            dtype=np.float64,
            order="C",
            copy=True,
        )

        self.initial.setflags(write=False)

        self.initial_value = float(
            self.initial[0, 0]
        )

    def _verify_original_available(self):

        probe = np.zeros(
            (1, self.dimension),
            dtype=np.float32,
        )

        self._original(probe)

    def _startup_equivalence(self):

        rng = np.random.default_rng(2026)

        probes = [
            np.zeros(
                (1, self.dimension),
                dtype=np.float32,
            ),

            np.ones(
                (1, self.dimension),
                dtype=np.float32,
            ),

            np.full(
                (1, self.dimension),
                -1.0,
                dtype=np.float32,
            ),
        ]

        probes.extend(
            rng.normal(
                0.0,
                1.0,
                size=(1, self.dimension),
            ).astype(np.float32)
            for _ in range(5)
        )

        for X in probes:

            baseline = self._original(X)
            candidate = self._fast(X)

            if not np.allclose(
                baseline,
                candidate,
                rtol=1e-10,
                atol=1e-12,
            ):
                raise CompatibilityError(
                    "Startup prediction mismatch"
                )

    def _validate_input(self, X):

        if type(X) is not np.ndarray:
            raise InputValidationError(
                "Expected numpy ndarray"
            )

        if X.shape != (1, self.dimension):
            raise InputValidationError(
                f"Unexpected input shape {X.shape}"
            )

        if X.dtype != np.float32:
            raise InputValidationError(
                f"Unexpected input dtype {X.dtype}"
            )

        if not X.flags.c_contiguous:
            raise InputValidationError(
                "Non-contiguous input"
            )

        if not X.flags.aligned:
            raise InputValidationError(
                "Unaligned input"
            )

        if not np.isfinite(X).all():
            raise InputValidationError(
                "Non-finite input"
            )

    @staticmethod
    def _validate_output(output):

        result = np.asarray(output)

        if result.shape != (1,):
            raise FastInferenceError(
                f"Unexpected prediction shape "
                f"{result.shape}"
            )

        if not np.isfinite(result).all():
            raise FastInferenceError(
                "Non-finite prediction"
            )

        return result

    def _original(self, X):

        return self._validate_output(
            self.model.predict(X)
        )

    def _fast(self, X):

        initial = self.initial

        if (
            initial is None
            or initial.shape != (1, 1)
            or initial.dtype != np.float64
            or initial.flags.writeable
            or initial[0, 0] != self.initial_value
        ):
            raise FastInferenceError(
                "Initial cache integrity failure"
            )

        raw = initial.copy()

        self.kernel(
            self.model.estimators_,
            X,
            self.model.learning_rate,
            raw,
        )

        return self._validate_output(
            raw.ravel()
        )

    def _fallback(self, stage, exc):

        self.effective_mode = "original"
        self.fallback_count += 1

        self.fallback_reason = (
            f"{stage}: {type(exc).__name__}: {exc}"
        )[:500]

        if stage == "startup":
            self.startup_fallbacks += 1
        else:
            self.runtime_fallbacks += 1

    def predict(self, X):

        # Preserve the original sklearn execution path
        # when fast inference has not been requested.

        if self.mode == "original":
            self.original_calls += 1
            return self.model.predict(X)

        try:
            self._validate_input(X)

        except InputValidationError:
            self.invalid_inputs += 1
            raise

        if self.effective_mode == "original":

            self.original_calls += 1
            return self._original(X)

        try:
            result = self._fast(X)

        except Exception as exc:

            if self.mode == "strict_fast":
                raise FastInferenceError(
                    f"{self.name} fast prediction failed"
                ) from exc

            self._fallback(
                "runtime",
                exc,
            )

            self.original_calls += 1

            try:
                return self._original(X)

            except Exception as baseline_error:

                raise FastInferenceError(
                    f"{self.name} both paths failed. "
                    f"Fast={exc!r}, "
                    f"original={baseline_error!r}"
                ) from baseline_error

        self.fast_calls += 1

        return result

    def summary(self):

        return {
            "adapter_version": ADAPTER_VERSION,
            "name": self.name,
            "requested_mode": self.mode,
            "effective_mode": self.effective_mode,
            "startup_validated": self.startup_validated,
            "fast_calls": self.fast_calls,
            "original_calls": self.original_calls,
            "invalid_inputs": self.invalid_inputs,
            "fallback_count": self.fallback_count,
            "startup_fallbacks": self.startup_fallbacks,
            "runtime_fallbacks": self.runtime_fallbacks,
            "fallback_reason": self.fallback_reason,
            "sklearn_version": sklearn.__version__,
        }
