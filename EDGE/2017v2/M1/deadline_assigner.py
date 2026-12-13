"""
M1/deadline_assigner.py

PRO-IDS M1 - Deadline budget assignment.

Supported modes:
    fixed
    uniform
    discrete
    service_aware

Service-aware deadline:

    D_i ~ Uniform(
        D_nominal * (1 - variation_ratio),
        D_nominal * (1 + variation_ratio)
    )

Deadline assignment does not use:
    - Attack labels
    - Detector predictions
    - Risk predictions
    - Latency predictions
    - Standardized model features

All deadline values are expressed in milliseconds.
"""

from __future__ import annotations

import hashlib
import math
import random

from dataclasses import dataclass
from typing import Any, Mapping

from .service_classifier import (
    OTHER_SERVICE,
    ServiceClassification,
    ServiceClassifier,
)


# ============================================================
# DEADLINE ASSIGNMENT RESULT
# ============================================================

@dataclass(frozen=True, slots=True)
class DeadlineAssignment:

    deadline_budget_ms: float

    mode: str
    source: str

    service: str

    nominal_ms: float | None

    min_ms: float
    max_ms: float

    variation_ratio: float | None

    seed: int

    classification: ServiceClassification | None

    def to_metadata(self) -> dict[str, Any]:

        metadata = {
            "deadline_assignment_mode": self.mode,
            "deadline_source": self.source,
            "deadline_budget_ms": self.deadline_budget_ms,
            "deadline_nominal_ms": self.nominal_ms,
            "deadline_min_ms": self.min_ms,
            "deadline_max_ms": self.max_ms,
            "deadline_variation_ratio": self.variation_ratio,
            "deadline_seed": self.seed,
            "service": self.service,
        }

        if self.classification is not None:

            classification = self.classification

            metadata.update({
                "service_protocol": classification.protocol,
                "service_src_port": classification.src_port,
                "service_dst_port": classification.dst_port,
                "service_matched_port": (
                    classification.matched_port
                ),
                "service_matched_endpoint": (
                    classification.matched_endpoint
                ),
                "service_classification_reason": (
                    classification.reason
                ),
            })

        return metadata


# ============================================================
# DEADLINE ASSIGNER
# ============================================================

class DeadlineAssigner:

    SUPPORTED_MODES = {
        "fixed",
        "uniform",
        "discrete",
        "service_aware",
    }

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        default_deadline_ms: float = 50.0,
        classifier: ServiceClassifier | None = None
    ):

        self.config = dict(config)

        self.enabled = self._validate_bool(
            self.config.get("enabled", False),
            "enabled"
        )

        self.mode = str(
            self.config.get("mode", "fixed")
        ).strip().lower()

        if self.mode not in self.SUPPORTED_MODES:

            raise ValueError(
                f"Unsupported deadline assignment mode: "
                f"{self.mode}"
            )

        self.seed = self.config.get("seed", 2026)

        if type(self.seed) is not int:

            raise ValueError(
                "Deadline seed must be an integer"
            )

        self.respect_source_deadline = (
            self._validate_bool(
                self.config.get(
                    "respect_source_deadline",
                    True
                ),
                "respect_source_deadline"
            )
        )

        self.default_deadline_ms = (
            self._positive_float(
                default_deadline_ms,
                "default_deadline_ms"
            )
        )

        self.classifier = (
            classifier
            if classifier is not None
            else ServiceClassifier()
        )

        self.fixed_ms = self.default_deadline_ms

        self.uniform_min_ms = None
        self.uniform_max_ms = None

        self.discrete_values_ms = []
        self.discrete_weights = []

        self.variation_ratio = None
        self.service_nominals = {}

        # Disabled mode preserves legacy behavior.

        if not self.enabled:
            return

        if self.mode == "fixed":

            self._configure_fixed()

        elif self.mode == "uniform":

            self._configure_uniform()

        elif self.mode == "discrete":

            self._configure_discrete()

        elif self.mode == "service_aware":

            self._configure_service_aware()

    # ========================================================
    # VALIDATION HELPERS
    # ========================================================

    @staticmethod
    def _validate_bool(
        value: Any,
        field_name: str
    ) -> bool:

        if type(value) is not bool:

            raise ValueError(
                f"{field_name} must be boolean"
            )

        return value

    @staticmethod
    def _finite_float(
        value: Any,
        field_name: str
    ) -> float:

        if isinstance(value, bool):

            raise ValueError(
                f"{field_name} cannot be boolean"
            )

        try:

            result = float(value)

        except (
            TypeError,
            ValueError,
            OverflowError
        ) as exc:

            raise ValueError(
                f"Invalid {field_name}: {value!r}"
            ) from exc

        if not math.isfinite(result):

            raise ValueError(
                f"{field_name} must be finite"
            )

        return result

    @classmethod
    def _positive_float(
        cls,
        value: Any,
        field_name: str
    ) -> float:

        result = cls._finite_float(
            value,
            field_name
        )

        if result <= 0:

            raise ValueError(
                f"{field_name} must be positive"
            )

        return result

    # ========================================================
    # FIXED CONFIGURATION
    # ========================================================

    def _configure_fixed(self) -> None:

        config = self.config.get("fixed", {})

        self.fixed_ms = self._positive_float(
            config.get(
                "value_ms",
                self.default_deadline_ms
            ),
            "fixed.value_ms"
        )

    # ========================================================
    # UNIFORM CONFIGURATION
    # ========================================================

    def _configure_uniform(self) -> None:

        config = self.config.get("uniform", {})

        self.uniform_min_ms = self._positive_float(
            config.get("min_ms", 50.0),
            "uniform.min_ms"
        )

        self.uniform_max_ms = self._positive_float(
            config.get("max_ms", 250.0),
            "uniform.max_ms"
        )

        if self.uniform_min_ms > self.uniform_max_ms:

            raise ValueError(
                "uniform.min_ms cannot exceed max_ms"
            )

    # ========================================================
    # DISCRETE CONFIGURATION
    # ========================================================

    def _configure_discrete(self) -> None:

        config = self.config.get("discrete", {})

        values = config.get(
            "values_ms",
            [50, 100, 150, 200, 250]
        )

        if not isinstance(values, (list, tuple)):

            raise ValueError(
                "discrete.values_ms must be a sequence"
            )

        if not values:

            raise ValueError(
                "discrete.values_ms cannot be empty"
            )

        self.discrete_values_ms = [

            self._positive_float(
                value,
                "discrete.values_ms"
            )

            for value in values
        ]

        weights = config.get("weights")

        if weights is None:

            weights = [1.0] * len(values)

        if not isinstance(weights, (list, tuple)):

            raise ValueError(
                "discrete.weights must be a sequence"
            )

        if len(weights) != len(values):

            raise ValueError(
                "Discrete values and weights "
                "must have equal lengths"
            )

        self.discrete_weights = [

            self._finite_float(
                weight,
                "discrete.weights"
            )

            for weight in weights
        ]

        if any(
            weight < 0
            for weight in self.discrete_weights
        ):

            raise ValueError(
                "Discrete weights cannot be negative"
            )

        total_weight = sum(self.discrete_weights)

        if (
            not math.isfinite(total_weight)
            or total_weight <= 0
        ):

            raise ValueError(
                "Total discrete weight must be "
                "positive and finite"
            )

        self.discrete_weights = [

            weight / total_weight

            for weight in self.discrete_weights
        ]

    # ========================================================
    # SERVICE-AWARE CONFIGURATION
    # ========================================================

    def _configure_service_aware(self) -> None:

        config = self.config.get(
            "service_aware",
            {}
        )

        distribution = str(
            config.get("distribution", "uniform")
        ).strip().lower()

        if distribution != "uniform":

            raise ValueError(
                "Service-aware deadline currently "
                "supports uniform distribution only"
            )

        self.variation_ratio = self._finite_float(
            config.get("variation_ratio", 0.20),
            "service_aware.variation_ratio"
        )

        if not 0 <= self.variation_ratio < 1:

            raise ValueError(
                "variation_ratio must satisfy "
                "0 <= ratio < 1"
            )

        services = config.get("services")

        if not isinstance(services, Mapping):

            raise ValueError(
                "service_aware.services must "
                "be a mapping"
            )

        for service, settings in services.items():

            name = str(service).strip().lower()

            if not name:

                raise ValueError(
                    "Service name cannot be empty"
                )

            if name in self.service_nominals:

                raise ValueError(
                    f"Duplicate service: {name}"
                )

            if isinstance(settings, Mapping):

                nominal = settings.get("nominal_ms")

            else:

                nominal = settings

            self.service_nominals[name] = (
                self._positive_float(
                    nominal,
                    f"services.{name}.nominal_ms"
                )
            )

        if OTHER_SERVICE not in self.service_nominals:

            raise ValueError(
                "Service-aware configuration "
                "requires an 'other' fallback"
            )

        # Validate all configured deadline ranges.

        for name, nominal in self.service_nominals.items():

            lower = nominal * (
                1.0 - self.variation_ratio
            )

            upper = nominal * (
                1.0 + self.variation_ratio
            )

            self._positive_float(
                lower,
                f"services.{name}.min_ms"
            )

            self._positive_float(
                upper,
                f"services.{name}.max_ms"
            )

    # ========================================================
    # DETERMINISTIC RANDOM GENERATOR
    # ========================================================

    def _rng_for_request(
        self,
        *,
        source_row_index: int,
        source_cycle: int
    ) -> random.Random:
        """
        Generate a request-specific deterministic RNG.

        The random sample depends on:
            - Experiment seed
            - Source cycle
            - Source row index

        It does not depend on:
            - Wall-clock time
            - Random M1 run ID
            - Thread scheduling
            - Previous RNG calls

        Reproducibility requires the same source ordering.
        """

        if (
            type(source_row_index) is not int
            or source_row_index < 0
        ):

            raise ValueError(
                "source_row_index must be "
                "a non-negative integer"
            )

        if (
            type(source_cycle) is not int
            or source_cycle < 0
        ):

            raise ValueError(
                "source_cycle must be "
                "a non-negative integer"
            )

        key = (
            f"PROIDS-DEADLINE-V1|"
            f"{self.seed}|"
            f"{source_cycle}|"
            f"{source_row_index}"
        ).encode("utf-8")

        digest = hashlib.sha256(key).digest()

        request_seed = int.from_bytes(
            digest,
            byteorder="big"
        )

        return random.Random(request_seed)

    # ========================================================
    # DEADLINE ASSIGNMENT
    # ========================================================

    def assign(
        self,
        *,
        row: Mapping[str, Any],
        source_row_index: int,
        source_cycle: int = 0,
        source_deadline_ms: float | None = None
    ) -> DeadlineAssignment:

        classification = None
        service = OTHER_SERVICE

        # Service classification is needed only when
        # service-aware assignment is enabled.

        if self.enabled and self.mode == "service_aware":

            classification = (
                self.classifier.classify_row(row)
            )

            service = classification.service

        def result(
            deadline_ms: float,
            source: str,
            nominal_ms: float | None,
            min_ms: float,
            max_ms: float,
            variation_ratio: float | None = None
        ) -> DeadlineAssignment:

            deadline_ms = self._positive_float(
                deadline_ms,
                "assigned_deadline_ms"
            )

            return DeadlineAssignment(
                deadline_budget_ms=deadline_ms,
                mode=(
                    self.mode
                    if self.enabled
                    else "legacy"
                ),
                source=source,
                service=service,
                nominal_ms=nominal_ms,
                min_ms=min_ms,
                max_ms=max_ms,
                variation_ratio=variation_ratio,
                seed=self.seed,
                classification=classification
            )

        # ----------------------------------------------------
        # Source deadline validation
        # ----------------------------------------------------

        if source_deadline_ms is not None:

            source_deadline_ms = self._positive_float(
                source_deadline_ms,
                "source_deadline_ms"
            )

        # ----------------------------------------------------
        # Disabled: preserve legacy behavior
        # ----------------------------------------------------

        if not self.enabled:

            if source_deadline_ms is not None:

                return result(
                    source_deadline_ms,
                    "source",
                    None,
                    source_deadline_ms,
                    source_deadline_ms
                )

            return result(
                self.default_deadline_ms,
                "legacy_default",
                self.default_deadline_ms,
                self.default_deadline_ms,
                self.default_deadline_ms
            )

        # ----------------------------------------------------
        # Respect explicit source deadline
        # ----------------------------------------------------

        if (
            self.respect_source_deadline
            and source_deadline_ms is not None
        ):

            return result(
                source_deadline_ms,
                "source",
                None,
                source_deadline_ms,
                source_deadline_ms
            )

        # ----------------------------------------------------
        # Fixed deadline
        # ----------------------------------------------------

        if self.mode == "fixed":

            return result(
                self.fixed_ms,
                "generated_fixed",
                self.fixed_ms,
                self.fixed_ms,
                self.fixed_ms
            )

        rng = self._rng_for_request(
            source_row_index=source_row_index,
            source_cycle=source_cycle
        )

        # ----------------------------------------------------
        # Uniform deadline
        # ----------------------------------------------------

        if self.mode == "uniform":

            lower = self.uniform_min_ms
            upper = self.uniform_max_ms

            deadline = rng.uniform(
                lower,
                upper
            )

            return result(
                deadline,
                "generated_uniform",
                None,
                lower,
                upper
            )

        # ----------------------------------------------------
        # Discrete deadline
        # ----------------------------------------------------

        if self.mode == "discrete":

            deadline = rng.choices(
                population=self.discrete_values_ms,
                weights=self.discrete_weights,
                k=1
            )[0]

            return result(
                deadline,
                "generated_discrete",
                None,
                min(self.discrete_values_ms),
                max(self.discrete_values_ms)
            )

        # ----------------------------------------------------
        # Service-aware deadline
        # ----------------------------------------------------

        if self.mode == "service_aware":

            nominal = self.service_nominals.get(
                service,
                self.service_nominals[OTHER_SERVICE]
            )

            ratio = self.variation_ratio

            lower = nominal * (1.0 - ratio)
            upper = nominal * (1.0 + ratio)

            deadline = rng.uniform(
                lower,
                upper
            )

            return result(
                deadline,
                "generated_service_aware",
                nominal,
                lower,
                upper,
                ratio
            )

        raise RuntimeError(
            f"Unhandled deadline mode: {self.mode}"
        )