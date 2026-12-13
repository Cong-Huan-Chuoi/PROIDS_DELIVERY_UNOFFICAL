
"""
M1/module.py

PRO-IDS M1 - Flow ingestion and request preparation.

Responsibilities:
    1. Read incoming flow features.
    2. Validate the canonical 77-feature schema.
    3. Generate request arrivals.
    4. Standardize raw features when required.
    5. Construct immutable FlowRequest objects.
    6. Maintain request preparation statistics.

Supported input representations:

    CICFLOWMETER / EDGE TESTBED:
        input_representation: raw

        Raw features are standardized using the original
        fitted StandardScaler after the feature-ready event.

    WINDOWS / CSV BENCHMARK:
        input_representation: scaled

        Features are already standardized.
        No additional scaling is performed.

M1 does not call M2-M5 directly.
"""

from __future__ import annotations

import logging
import math
import time
import uuid

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping

import yaml

from .arrival_scheduler import ArrivalScheduler

from .deadline_assigner import (
    DeadlineAssigner,
    DeadlineAssignment,
)

from .preprocessor import (
    FeaturePreprocessor,
    InvalidRequestRow,
    PreprocessorConfig,
)

from .request import FlowRequest

from .schema import normalize_column_name

from .source import (
    CsvFlowSource,
    StdinFlowSource,
    SyntheticFlowSource,
)


LOG = logging.getLogger("PRO_IDS.M1")


# ============================================================
# M1 STATISTICS
# ============================================================

@dataclass(slots=True)
class M1Stats:

    source_rows_read: int = 0

    requests_emitted: int = 0

    invalid_rows_dropped: int = 0

    deadline_fallback_rows: int = 0

    labels_missing: int = 0

    duplicate_ids_renamed: int = 0

    # Additional preprocessing statistics.
    standardized_requests: int = 0

    standardization_failures: int = 0

    total_standardization_ms: float = 0.0

    # Deadline statistics for successfully emitted requests.

    deadline_assigned_requests: int = 0

    deadline_generated_requests: int = 0

    deadline_source_requests: int = 0

    deadline_assignment_failures: int = 0

    total_deadline_assignment_ms: float = 0.0

    total_deadline_budget_ms: float = 0.0

    min_deadline_budget_ms: float | None = None

    max_deadline_budget_ms: float | None = None

    service_counts: Counter[str] = field(
        default_factory=Counter
    )

    deadline_source_counts: Counter[str] = field(
        default_factory=Counter
    )

    service_deadline_stats: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )


# ============================================================
# M1 MODULE
# ============================================================

class M1Module:
    """
    Prepare incoming flows as canonical PRO-IDS requests.
    """

    def __init__(
        self,
        config_path: str | Path = "config.yaml"
    ) -> None:

        # ====================================================
        # 0. LOAD CONFIGURATION
        # ====================================================

        self.config_path = (
            Path(config_path)
            .expanduser()
            .resolve()
        )

        if not self.config_path.is_file():

            raise FileNotFoundError(
                f"M1 config not found: {self.config_path}"
            )

        with self.config_path.open(
            "r",
            encoding="utf-8"
        ) as stream:

            root_config = yaml.safe_load(stream) or {}

        if not isinstance(root_config, dict):

            raise ValueError(
                "Configuration must contain a YAML mapping"
            )

        cfg = root_config.get("m1", {})

        if not isinstance(cfg, dict):

            raise ValueError(
                "config section 'm1' must be a mapping"
            )

        self.project_root = self.config_path.parent

        self.input_cfg = cfg.get("input", {})

        self.preprocessing_cfg = cfg.get(
            "preprocessing",
            {}
        )

        self.arrival_cfg = cfg.get("arrival", {})

        self.ingress_cfg = cfg.get("ingress", {})

        self.deadline_cfg = cfg.get(
            "deadline_assignment",
            {}
        )

        if not isinstance(self.deadline_cfg, dict):

            raise ValueError(
                "m1.deadline_assignment must be a mapping"
            )

        if not all(
            isinstance(part, dict)
            for part in (
                self.input_cfg,
                self.preprocessing_cfg,
                self.arrival_cfg,
                self.ingress_cfg
            )
        ):

            raise ValueError(
                "m1.input, m1.preprocessing, "
                "m1.arrival and m1.ingress "
                "must be mappings"
            )

        # ====================================================
        # 1. INPUT SOURCE
        # ====================================================

        self.source_mode = str(
            self.input_cfg.get(
                "mode",
                "csv"
            )
        ).strip().lower()

        self.max_requests = self.input_cfg.get(
            "num_requests",
            5000
        )

        if self.max_requests is not None:

            self.max_requests = int(
                self.max_requests
            )

            if self.max_requests < 0:

                raise ValueError(
                    "m1.input.num_requests "
                    "must be >= 0 or null"
                )

        self.repeat_source = bool(
            self.input_cfg.get(
                "repeat_source",
                False
            )
        )

        if (
            self.repeat_source
            and self.max_requests is None
        ):

            raise ValueError(
                "repeat_source requires finite num_requests"
            )

        # ====================================================
        # 2. FEATURE PREPROCESSING
        # ====================================================

        self.invalid_policy = str(
            self.input_cfg.get(
                "invalid_row_policy",
                "drop"
            )
        ).strip().lower()

        # ----------------------------------------------------
        # CICFLOWMETER / EDGE TESTBED
        #
        # input_representation: raw
        #
        # The input CSV contains raw flow features.
        # M1 must apply the original StandardScaler.
        #
        # ----------------------------------------------------
        # WINDOWS / CSV BENCHMARK
        #
        # input_representation: scaled
        #
        # The input CSV has already been standardized.
        # M1 must NOT apply the scaler again.
        #
        # The default is "scaled" for compatibility with
        # the original Windows benchmark configuration.
        # ----------------------------------------------------

        self.input_representation = str(
            self.preprocessing_cfg.get(
                "input_representation",
                "scaled"
            )
        ).strip().lower()

        if self.input_representation not in {
            "raw",
            "scaled"
        }:

            raise ValueError(
                "m1.preprocessing.input_representation "
                "must be 'raw' or 'scaled'"
            )

        scaler_path = self.preprocessing_cfg.get(
            "scaler_path"
        )

        # ----------------------------------------------------
        # CICFLOWMETER / EDGE TESTBED
        # ----------------------------------------------------

        if self.input_representation == "raw":

            if scaler_path is None:

                raise ValueError(
                    "scaler_path is required "
                    "for raw input features"
                )

            scaler_path = Path(
                scaler_path
            ).expanduser()

            if not scaler_path.is_absolute():

                scaler_path = (
                    self.project_root / scaler_path
                ).resolve()

            if not scaler_path.is_file():

                raise FileNotFoundError(
                    f"Scaler not found: {scaler_path}"
                )

        # ----------------------------------------------------
        # WINDOWS / CSV BENCHMARK
        # ----------------------------------------------------

        else:

            if scaler_path is not None:

                raise ValueError(
                    "Already-scaled input must not "
                    "specify a scaler_path"
                )

        self.scaler_path = scaler_path

        # Initialize the feature preprocessor.
        #
        # In raw mode:
        #     The fitted scaler is loaded once.
        #
        # In scaled mode:
        #     No scaler is loaded.

        self.preprocessor = FeaturePreprocessor(
            PreprocessorConfig(
                invalid_row_policy=self.invalid_policy,
                input_representation=(
                    self.input_representation
                ),
                scaler_path=self.scaler_path
            )
        )

        # Version of the feature representation sent to Cloud.
        #
        # Preserve the original protocol identifier for
        # compatibility with the current M5 implementation.

        self.preprocessing_version = str(
            self.input_cfg.get(
                "preprocessing_version",
                "cicids2017v2-77f-input-as-provided-v1"
            )
        ).strip()

        if not self.preprocessing_version:

            raise ValueError(
                "m1.input.preprocessing_version "
                "cannot be empty"
            )

        LOG.info(
            "M1 preprocessing: representation=%s, scaler=%s",
            self.input_representation,
            self.scaler_path
        )

        # ====================================================
        # 3. REQUEST METADATA
        # ====================================================

        self.deadline_column = str(
            self.input_cfg.get(
                "deadline_column",
                "deadline_budget_ms"
            )
        )

        self.default_deadline_ms = float(
            self.input_cfg.get(
                "default_deadline_ms",
                12.0
            )
        )

        if (
            not math.isfinite(self.default_deadline_ms)
            or self.default_deadline_ms <= 0
        ):

            raise ValueError(
                "default_deadline_ms must be finite and > 0"
            )

        self.deadline_assigner = DeadlineAssigner(
            self.deadline_cfg,
            default_deadline_ms=self.default_deadline_ms
        )

        LOG.info(
            "M1 deadline assignment: enabled=%s, mode=%s, seed=%s",
            self.deadline_assigner.enabled,
            self.deadline_assigner.mode,
            self.deadline_assigner.seed
        )

        self.request_id_column = str(
            self.input_cfg.get(
                "request_id_column",
                "request_id"
            )
        )

        self.timestamp_column = str(
            self.input_cfg.get(
                "timestamp_column",
                "timestamp"
            )
        )

        # CICFLOWMETER:
        #     label_column: null
        #
        # WINDOWS BENCHMARK:
        #     label_column: auto

        self.label_column = self.input_cfg.get(
            "label_column",
            "auto"
        )

        self.encoding = str(
            self.input_cfg.get(
                "encoding",
                "latin-1"
            )
        )

        # ====================================================
        # 4. ARRIVAL SCHEDULER
        # ====================================================

        self.arrival_mode = str(
            self.arrival_cfg.get(
                "mode",
                "constant"
            )
        ).strip().lower()

        rate = self.arrival_cfg.get(
            "rate_per_sec",
            500.0
        )

        self.rate_per_sec = (
            None
            if rate is None
            else float(rate)
        )

        self.pace = bool(
            self.arrival_cfg.get(
                "pace",
                True
            )
        )

        self.open_loop = bool(
            self.arrival_cfg.get(
                "open_loop",
                True
            )
        )

        self.seed = int(
            self.arrival_cfg.get(
                "seed",
                2026
            )
        )

        self.scheduler = ArrivalScheduler(
            mode=self.arrival_mode,
            rate_per_sec=self.rate_per_sec,
            seed=self.seed
        )

        # ====================================================
        # 5. INGRESS QUEUE
        # ====================================================

        self.ingress_queue_capacity = int(
            self.ingress_cfg.get(
                "queue_capacity",
                1000
            )
        )

        self.overflow_policy = str(
            self.ingress_cfg.get(
                "overflow_policy",
                "drop_newest"
            )
        ).strip().lower()

        if self.ingress_queue_capacity <= 0:

            raise ValueError(
                "m1.ingress.queue_capacity must be > 0"
            )

        if self.overflow_policy != "drop_newest":

            raise ValueError(
                "Only drop_newest is currently supported"
            )

        # ====================================================
        # 6. INITIALIZE SOURCE
        # ====================================================

        if self.source_mode == "csv":

            # CICFLOWMETER / EDGE TESTBED:
            # csv_path points to the raw features77.csv.
            #
            # WINDOWS / CSV BENCHMARK:
            # csv_path points to the standardized dataset.

            csv_path = Path(
                str(
                    self.input_cfg.get(
                        "csv_path",
                        "D:/CICIDS2017v2/"
                        "CICIDS2017v2_test_requests.csv"
                    )
                )
            ).expanduser()

            if not csv_path.is_absolute():

                csv_path = (
                    self.project_root / csv_path
                ).resolve()

            self.source = CsvFlowSource(
                csv_path,
                encoding=self.encoding
            )

            self.is_synthetic = False

        elif self.source_mode == "stdin":

            # Live CICFlowMeter emits raw NDJSON records.
            # Ports remain metadata, not model features.

            if self.input_representation != "raw":

                raise ValueError(
                    "Live stdin requires "
                    "input_representation='raw'"
                )

            if self.repeat_source:

                raise ValueError(
                    "Live stdin cannot be repeated"
                )

            if self.arrival_mode != "unpaced" or self.pace:

                raise ValueError(
                    "Live stdin requires arrival.mode='unpaced' "
                    "and arrival.pace=false"
                )

            self.source = StdinFlowSource()

            self.is_synthetic = False

        elif self.source_mode == "synthetic":

            # Preserve the original synthetic benchmark.
            # Synthetic vectors are not treated as real
            # raw CICFlowMeter features.

            if self.input_representation == "raw":

                raise ValueError(
                    "Synthetic source requires "
                    "input_representation='scaled'"
                )

            self.source = SyntheticFlowSource(
                n=self.max_requests or 0,
                seed=self.seed
            )

            self.is_synthetic = True

        else:

            raise ValueError(
                "m1.input.mode must be "
                "'csv', 'stdin' or 'synthetic'"
            )

        # ====================================================
        # 7. INTERNAL STATE
        # ====================================================

        self.stats = M1Stats()

        self.run_id = uuid.uuid4().hex[:12]

        self._seen_request_ids: set[str] = set()

    # ========================================================
    # METADATA HELPERS
    # ========================================================

    @staticmethod
    def _header_lookup_from_row(
        row: Mapping[str, Any]
    ) -> dict[str, str]:

        return {
            normalize_column_name(key): key
            for key in row.keys()
        }

    @staticmethod
    def _read_optional(
        row: Mapping[str, Any],
        normalized_lookup: Mapping[str, str],
        column_name: str
    ) -> str | None:

        original = normalized_lookup.get(
            normalize_column_name(column_name)
        )

        value = (
            None
            if original is None
            else row.get(original)
        )

        if value is None or str(value).strip() == "":

            return None

        return str(value).strip()

    # ========================================================
    # DEADLINE
    # ========================================================

    def _source_deadline_for_row(
        self,
        row: Mapping[str, Any],
        normalized_lookup: Mapping[str, str]
    ) -> float | None:
        """
        Read and validate an optional source deadline.

        Missing source deadlines are represented by None.
        DeadlineAssigner determines the actual fallback
        or generated deadline.
        """

        raw = self._read_optional(
            row,
            normalized_lookup,
            self.deadline_column
        )

        if raw is None:

            return None

        try:

            value = float(raw)

        except (TypeError, ValueError, OverflowError):

            raise InvalidRequestRow(
                f"Invalid deadline: {raw!r}"
            ) from None

        if not math.isfinite(value) or value <= 0:

            raise InvalidRequestRow(
                f"Deadline must be finite and > 0: {raw!r}"
            )

        return value

    def _deadline_for_row(
        self,
        row: Mapping[str, Any],
        normalized_lookup: Mapping[str, str],
        *,
        source_row_index: int,
        source_cycle: int
    ) -> DeadlineAssignment:
        """
        Assign the request deadline using source metadata.

        Service identification must use raw protocol and
        port values, never standardized protocol values.
        """

        source_deadline_ms = self._source_deadline_for_row(
            row,
            normalized_lookup
        )

        assignment_row = row

        # Already-scaled benchmark inputs cannot provide
        # a trustworthy raw protocol feature.
        #
        # Use the other-service fallback instead of
        # interpreting a standardized value as IP protocol.

        if (
            self.input_representation == "scaled"
            or self.is_synthetic
        ):

            assignment_row = {}

        return self.deadline_assigner.assign(
            row=assignment_row,
            source_row_index=source_row_index,
            source_cycle=source_cycle,
            source_deadline_ms=source_deadline_ms
        )

    def _record_deadline_assignment(
        self,
        assignment: DeadlineAssignment,
        assignment_ms: float
    ) -> None:
        """
        Record deadline statistics for emitted requests.
        """

        stats = self.stats

        budget = assignment.deadline_budget_ms

        service = assignment.service

        origin = assignment.source

        stats.deadline_assigned_requests += 1

        stats.total_deadline_assignment_ms += assignment_ms

        stats.total_deadline_budget_ms += budget

        if origin == "source":

            stats.deadline_source_requests += 1

        elif origin == "legacy_default":

            stats.deadline_fallback_rows += 1

        elif origin.startswith("generated_"):

            stats.deadline_generated_requests += 1

        stats.service_counts[service] += 1

        stats.deadline_source_counts[origin] += 1

        if stats.min_deadline_budget_ms is None:

            stats.min_deadline_budget_ms = budget

        else:

            stats.min_deadline_budget_ms = min(
                stats.min_deadline_budget_ms,
                budget
            )

        if stats.max_deadline_budget_ms is None:

            stats.max_deadline_budget_ms = budget

        else:

            stats.max_deadline_budget_ms = max(
                stats.max_deadline_budget_ms,
                budget
            )

        service_stats = stats.service_deadline_stats.setdefault(
            service,
            {
                "count": 0,
                "total_ms": 0.0,
                "min_ms": budget,
                "max_ms": budget,
            }
        )

        service_stats["count"] += 1

        service_stats["total_ms"] += budget

        service_stats["min_ms"] = min(
            service_stats["min_ms"],
            budget
        )

        service_stats["max_ms"] = max(
            service_stats["max_ms"],
            budget
        )

    # ========================================================
    # SOURCE ITERATION
    # ========================================================

    def _source_iter(
        self,
        repeat: bool
    ) -> Iterator[tuple[int, int, dict[str, Any]]]:

        cycle = 0

        while True:

            rows_this_cycle = 0

            for row_index, row in self.source.iter_rows():

                rows_this_cycle += 1

                yield cycle, row_index, row

            if not repeat:

                break

            if rows_this_cycle == 0:

                raise RuntimeError(
                    "M1 source is empty; cannot repeat"
                )

            cycle += 1

    # ========================================================
    # INVALID ROW HANDLING
    # ========================================================

    def _record_invalid_row(
        self,
        row_index: int,
        cycle: int,
        exc: Exception
    ) -> None:

        self.stats.invalid_rows_dropped += 1

        if self.stats.invalid_rows_dropped <= 10:

            LOG.warning(
                "Dropped row %d, cycle %d: %s",
                row_index,
                cycle,
                exc
            )

    # ========================================================
    # REQUEST GENERATION
    # ========================================================

    def iter_requests(
        self,
        *,
        max_requests: int | None = None,
        pace: bool | None = None
    ) -> Iterator[FlowRequest]:

        """
        Generate FlowRequest objects.

        CICFLOWMETER / EDGE TESTBED:
            1. Read and validate raw features.
            2. Wait for the simulated feature-ready event.
            3. Record t0_mono.
            4. Classify service and assign deadline.
            5. Apply the original StandardScaler.
            6. Construct FlowRequest.

        WINDOWS / CSV BENCHMARK:
            1. Read already-standardized features.
            2. Wait for the simulated feature-ready event.
            3. Record t0_mono.
            4. Construct FlowRequest without scaling again.

        Deadline accounting includes:
            - Service classification and deadline assignment.
            - Online feature standardization, when enabled.
            - Request construction.
            - Ingress queue waiting.
            - M3 predictor execution.
            - M4 policy execution.
            - Dispatch and inference.
            - Network transfer for Cloud offloading.

        CSV reading and initial feature validation before
        the simulated arrival event are treated as offline
        source preparation in the current replay test.

        Live mode receives raw NDJSON flow records directly
        from CICFlowMeter through stdin.

        Deadline accounting starts after Python has received
        and validated the flow features. Packet accumulation,
        feature extraction in CICFlowMeter and pipe waiting
        before t0 are not included.

        Service classification and deadline assignment are
        performed after t0, before online standardization.
        """

        # ----------------------------------------------------
        # Determine request limit
        # ----------------------------------------------------

        limit = (
            self.max_requests
            if max_requests is None
            else int(max_requests)
        )

        if limit is not None and limit < 0:

            raise ValueError(
                "max_requests must be >= 0 or None"
            )

        # ----------------------------------------------------
        # Determine pacing mode
        # ----------------------------------------------------

        use_pacing = (
            self.pace
            if pace is None
            else bool(pace)
        )

        if (
            self.arrival_mode == "unpaced"
            or self.source_mode == "stdin"
        ):

            use_pacing = False

        # ----------------------------------------------------
        # Reset per-run state
        # ----------------------------------------------------

        self.stats = M1Stats()

        self._seen_request_ids.clear()

        self.scheduler = ArrivalScheduler(
            mode=self.arrival_mode,
            rate_per_sec=self.rate_per_sec,
            seed=self.seed
        )

        run_start_mono = time.perf_counter()

        previous_offset = 0.0

        emitted = 0

        # Number of valid source arrival events.
        # Kept separate from successfully emitted requests
        # because online standardization can fail.

        arrival_index = 0

        current_cycle = 0

        emitted_before_cycle = 0

        if limit == 0:

            return

        # ====================================================
        # MAIN SOURCE LOOP
        # ====================================================

        for cycle, row_index, row in self._source_iter(
            self.repeat_source
        ):

            if cycle != current_cycle:

                if emitted == emitted_before_cycle:

                    raise RuntimeError(
                        "No valid request was emitted in "
                        "a complete source cycle"
                    )

                current_cycle = cycle

                emitted_before_cycle = emitted

            self.stats.source_rows_read += 1

            # =================================================
            # STEP 1. FEATURE EXTRACTION AND VALIDATION
            # =================================================

            try:

                header_lookup = (
                    self.source.header_lookup
                    if not self.is_synthetic
                    else self._header_lookup_from_row(row)
                )

                # ---------------------------------------------
                # CICFLOWMETER / EDGE TESTBED
                # ---------------------------------------------

                if self.input_representation == "raw":

                    # Extract the canonical 77 raw features.
                    #
                    # Do not apply StandardScaler here.
                    # Standardization must happen after t0.

                    x = self.preprocessor.extract_features(
                        row,
                        header_lookup,
                        apply_scaling=False
                    )

                # ---------------------------------------------
                # WINDOWS / CSV BENCHMARK
                # ---------------------------------------------

                else:

                    # Features are already standardized.
                    #
                    # Preserve the original behavior:
                    # validate and convert to float32.

                    x = self.preprocessor.extract_features(
                        row,
                        header_lookup
                    )

                # ---------------------------------------------
                # Extract ground truth, when available.
                # ---------------------------------------------

                true_label = self.preprocessor.extract_label(
                    row,
                    header_lookup,
                    label_column=self.label_column
                )

            except (
                InvalidRequestRow,
                KeyError,
                TypeError,
                ValueError
            ) as exc:

                self._record_invalid_row(
                    row_index,
                    cycle,
                    exc
                )

                continue

            # =================================================
            # STEP 2. REQUEST ID
            # =================================================

            source_id = self._read_optional(
                row,
                header_lookup,
                self.request_id_column
            )

            request_id = (
                source_id
                or f"{self.run_id}_req_{arrival_index:06d}"
            )

            duplicate_id = (
                request_id in self._seen_request_ids
            )

            if duplicate_id:

                request_id = (
                    f"{request_id}_c{cycle}_i{row_index}"
                )

                # Protect against an additional collision
                # with an existing source-provided ID.

                while request_id in self._seen_request_ids:

                    request_id = (
                        f"{request_id}_{uuid.uuid4().hex[:8]}"
                    )

            # =================================================
            # STEP 3. SOURCE TIMESTAMP
            # =================================================

            source_timestamp = self._read_optional(
                row,
                header_lookup,
                self.timestamp_column
            )

            # source_timestamp is flow metadata.
            #
            # It must not be confused with t0_mono,
            # which is an Edge-local monotonic timestamp.

            # =================================================
            # STEP 4. SCHEDULED ARRIVAL
            # =================================================

            scheduled_offset = self.scheduler.offset(
                request_index=arrival_index,
                previous_offset=previous_offset
            )

            previous_offset = scheduled_offset

            scheduled_mono = (
                run_start_mono + scheduled_offset
            )

            arrival_index += 1

            # =================================================
            # STEP 5. FEATURE-READY TIME t0
            # =================================================

            if use_pacing:

                # Actual Edge-local monotonic arrival time.
                #
                # Preserve the original scheduler behavior:
                # scheduler lateness shifts t0 to the actual
                # feature-ready event.

                t0_mono = self.scheduler.wait_until(
                    scheduled_mono
                )

                lateness_ms = self.scheduler.lateness_ms(
                    t0_mono,
                    scheduled_mono
                )

            else:

                # Without pacing, the feature vector becomes
                # available immediately.

                t0_mono = time.perf_counter()

                lateness_ms = 0.0

            # Live arrival offsets reflect observed flow arrivals,
            # not artificial CSV replay scheduling.

            if self.source_mode == "stdin":

                scheduled_offset = (
                    t0_mono - run_start_mono
                )

                previous_offset = scheduled_offset

            # Deadline classification and generation occur
            # after t0 and consume the deadline budget.

            assignment_start_mono = time.perf_counter()

            try:

                deadline_assignment = self._deadline_for_row(
                    row,
                    header_lookup,
                    source_row_index=row_index,
                    source_cycle=cycle
                )

            except (
                InvalidRequestRow,
                KeyError,
                TypeError,
                ValueError,
                OverflowError
            ) as exc:

                self.stats.deadline_assignment_failures += 1

                self._record_invalid_row(
                    row_index,
                    cycle,
                    exc
                )

                continue

            deadline_assignment_ms = (
                time.perf_counter()
                - assignment_start_mono
            ) * 1000.0

            deadline_ms = (
                deadline_assignment.deadline_budget_ms
            )

            # Absolute request deadline.
            #
            # All processing performed after t0 consumes
            # the deadline budget.

            deadline_at_mono = (
                t0_mono + deadline_ms / 1000.0
            )

            # =================================================
            # STEP 6. ONLINE FEATURE STANDARDIZATION
            # =================================================

            standardization_ms = 0.0

            # ---------------------------------------------
            # CICFLOWMETER / EDGE TESTBED
            # ---------------------------------------------

            if self.input_representation == "raw":

                # t0 has already been recorded.
                #
                # Therefore, StandardScaler processing
                # consumes the request deadline budget.

                scale_start_mono = time.perf_counter()

                try:

                    x = self.preprocessor.standardize_features(
                        x
                    )

                except (
                    InvalidRequestRow,
                    TypeError,
                    ValueError
                ) as exc:

                    self.stats.standardization_failures += 1

                    self._record_invalid_row(
                        row_index,
                        cycle,
                        exc
                    )

                    continue

                standardization_ms = (
                    time.perf_counter()
                    - scale_start_mono
                ) * 1000.0

                self.stats.standardized_requests += 1

                self.stats.total_standardization_ms += (
                    standardization_ms
                )

                feature_space = "standardized_by_m1"

            # ---------------------------------------------
            # WINDOWS / CSV BENCHMARK
            # ---------------------------------------------

            else:

                # No additional StandardScaler operation.
                #
                # The original input CSV was standardized
                # before running the benchmark.

                feature_space = "prestandardized_input"

            # =================================================
            # STEP 7. UPDATE REQUEST METADATA STATISTICS
            # =================================================

            if duplicate_id:

                self.stats.duplicate_ids_renamed += 1

            self._seen_request_ids.add(request_id)

            if true_label is None:

                self.stats.labels_missing += 1

            # =================================================
            # STEP 8. CONSTRUCT FLOW REQUEST
            # =================================================

            # FlowRequest computes b_i from the exact
            # serialized application payload.
            #
            # No estimated byte formula is introduced.

            request = FlowRequest(

                request_id=request_id,

                # Both input modes produce a standardized
                # 77-dimensional float32 feature vector.

                x=x,

                deadline_budget_ms=deadline_ms,

                t0_mono=t0_mono,

                deadline_at_mono=deadline_at_mono,

                request_size_bytes=None,

                true_label=true_label,

                source_row_index=row_index,

                source_timestamp=source_timestamp,

                scheduled_arrival_s=float(
                    scheduled_offset
                ),

                source_cycle=cycle,

                is_synthetic=self.is_synthetic,

                preprocessing_version=(
                    self.preprocessing_version
                ),

                metadata={

                    **deadline_assignment.to_metadata(),

                    "deadline_assignment_ms": (
                        float(deadline_assignment_ms)
                    ),

                    "m1_run_id": self.run_id,

                    "source_mode": self.source_mode,

                    "feature_dim": int(x.size),

                    "feature_space": feature_space,

                    "input_representation": (
                        self.input_representation
                    ),

                    "preprocessing_version": (
                        self.preprocessing_version
                    ),

                    "standardization_ms": (
                        float(standardization_ms)
                    ),

                    "deadline_start_event": (
                        "edge_feature_vector_ready"
                    ),

                    "request_payload_encoding": (
                        "compact_json_utf8_application_body"
                    ),

                    "scheduled_arrival_s": (
                        float(scheduled_offset)
                    ),

                    "producer_lateness_ms": (
                        float(lateness_ms)
                    )
                }
            )

            # =================================================
            # STEP 9. EMIT REQUEST
            # =================================================

            self._record_deadline_assignment(
                deadline_assignment,
                deadline_assignment_ms
            )

            emitted += 1

            self.stats.requests_emitted = emitted

            yield request

            if (
                limit is not None
                and emitted >= limit
            ):

                break

    # ========================================================
    # STATISTICS
    # ========================================================

    def summary(self) -> dict[str, Any]:

        mean_standardization_ms = (

            self.stats.total_standardization_ms
            / self.stats.standardized_requests

            if self.stats.standardized_requests > 0

            else 0.0
        )

        assigned = self.stats.deadline_assigned_requests

        mean_deadline_budget_ms = (
            self.stats.total_deadline_budget_ms / assigned
            if assigned > 0
            else None
        )

        mean_deadline_assignment_ms = (
            self.stats.total_deadline_assignment_ms / assigned
            if assigned > 0
            else 0.0
        )

        service_deadline_summary = {

            service: {
                "count": values["count"],
                "min_ms": values["min_ms"],
                "mean_ms": (
                    values["total_ms"] / values["count"]
                ),
                "max_ms": values["max_ms"],
            }

            for service, values
            in sorted(self.stats.service_deadline_stats.items())
        }

        return {

            # Deadline assignment statistics.

            "deadline_assignment_enabled": (
                self.deadline_assigner.enabled
            ),

            "deadline_assignment_mode": (
                self.deadline_assigner.mode
                if self.deadline_assigner.enabled
                else "legacy"
            ),

            "deadline_seed": self.deadline_assigner.seed,

            "deadline_assigned_requests": assigned,

            "deadline_generated_requests": (
                self.stats.deadline_generated_requests
            ),

            "deadline_source_requests": (
                self.stats.deadline_source_requests
            ),

            "deadline_assignment_failures": (
                self.stats.deadline_assignment_failures
            ),

            "min_deadline_budget_ms": (
                self.stats.min_deadline_budget_ms
            ),

            "mean_deadline_budget_ms": (
                mean_deadline_budget_ms
            ),

            "max_deadline_budget_ms": (
                self.stats.max_deadline_budget_ms
            ),

            "total_deadline_assignment_ms": (
                self.stats.total_deadline_assignment_ms
            ),

            "mean_deadline_assignment_ms": (
                mean_deadline_assignment_ms
            ),

            "service_counts": dict(
                sorted(self.stats.service_counts.items())
            ),

            "deadline_source_counts": dict(
                sorted(self.stats.deadline_source_counts.items())
            ),

            "service_deadline_stats": (
                service_deadline_summary
            ),

            # ------------------------------------------------
            # Original M1 statistics
            # ------------------------------------------------

            "run_id": self.run_id,

            "source_mode": self.source_mode,

            "arrival_mode": self.arrival_mode,

            "rate_per_sec": self.rate_per_sec,

            "preprocessing_version": (
                self.preprocessing_version
            ),

            "source_rows_read": (
                self.stats.source_rows_read
            ),

            "requests_emitted": (
                self.stats.requests_emitted
            ),

            "invalid_rows_dropped": (
                self.stats.invalid_rows_dropped
            ),

            "deadline_fallback_rows": (
                self.stats.deadline_fallback_rows
            ),

            "labels_missing": (
                self.stats.labels_missing
            ),

            "duplicate_ids_renamed": (
                self.stats.duplicate_ids_renamed
            ),

            "ingress_queue_capacity": (
                self.ingress_queue_capacity
            ),

            "overflow_policy": self.overflow_policy,

            # ------------------------------------------------
            # Additional preprocessing statistics
            # ------------------------------------------------

            "input_representation": (
                self.input_representation
            ),

            "scaler_path": (
                str(self.scaler_path)
                if self.scaler_path is not None
                else None
            ),

            "standardized_requests": (
                self.stats.standardized_requests
            ),

            "standardization_failures": (
                self.stats.standardization_failures
            ),

            "total_standardization_ms": (
                self.stats.total_standardization_ms
            ),

            "mean_standardization_ms": (
                mean_standardization_ms
            )
        }
