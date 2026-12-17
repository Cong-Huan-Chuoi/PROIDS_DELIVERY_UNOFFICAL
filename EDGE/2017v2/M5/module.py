# -*- coding: utf-8 -*-
"""Distributed M5 Edge runner; remote Cloud over TCP."""
from __future__ import annotations

import csv
import json
import math
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import joblib
import numpy as np

from M1.module import M1Module
from M1.request import FlowRequest
from M1.schema import FEATURE_COLUMNS
from M2.monitor import SystemMonitor
from M3.predictor_manager import PredictorManager
from M4.action import Action, Decision
from M4.controller import M4Controller


# ---------------------------------------------------------------------------
# Detector implementations
# ---------------------------------------------------------------------------

from .detectors import EdgeINT7Detector, CloudFP32Detector
from .transport import CloudClient, CloudTransportError

# ---------------------------------------------------------------------------
# Work item / run summary
# ---------------------------------------------------------------------------

@dataclass
class M5Task:
    request: FlowRequest
    record: dict[str, Any]
    decision: Decision
    state_snapshot: dict[str, Any]
    request_body: bytes | None = None
    dispatch_mono: float = 0.0
    cloud_queue_enter_mono: float = 0.0
    upload_arrival_mono: float = 0.0


@dataclass
class M5RunResult:
    run_id: str
    output_dir: Path
    summary: dict[str, Any]
    records: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# Main M5 orchestrator
# ---------------------------------------------------------------------------

class M5Runner:
    def __init__(
        self,
        config_path: str | Path,
        *,
        output_dir: str | Path | None = None,
        run_id: str | None = None,
        decision_mode: str | None = None,
        force_route: str | None = None,
    ):
        import yaml

        self.config_path = Path(config_path).expanduser().resolve()
        self.project_root = self.config_path.parent
        with self.config_path.open("r", encoding="utf-8") as stream:
            self.config = yaml.safe_load(stream) or {}
        self.run_id = run_id or datetime.now(timezone.utc).strftime("m5_%Y%m%dT%H%M%S_") + uuid.uuid4().hex[:8]

        m5_cfg = self.config.get("m5", {}) or {}
        if not self.config.get("m2", {}).get("cloud", {}).get("remote_telemetry", False):
            raise ValueError("remote_telemetry must be enabled")
        self.edge_cfg = m5_cfg.get("edge", {}) or {}
        self.cloud_cfg = m5_cfg.get("cloud", {}) or {}
        self.network_cfg = m5_cfg.get("network", {}) or {}

        base_output = Path(output_dir or m5_cfg.get("output_dir", "results/M5")).expanduser()
        if not base_output.is_absolute():
            base_output = (self.project_root / base_output).resolve()
        # Default runs are isolated by run_id. An explicit --output-dir is
        # treated as the exact destination and is refreshed for this run.
        self.output_dir = base_output if output_dir is not None else base_output / self.run_id
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Keep M2/M4 log files under this run output folder. Clear only those
        # two per-run append-only logs if the caller explicitly reuses a folder.
        m2_log_dir = self.output_dir / "m2"
        m2_log_dir.mkdir(parents=True, exist_ok=True)
        (m2_log_dir / "m2_monitoring.jsonl").unlink(missing_ok=True)
        (self.output_dir / "m4_decisions.jsonl").unlink(missing_ok=True)
        self.config.setdefault("m2", {}).setdefault("logging", {})["output_dir"] = str(m2_log_dir)
        self.config["m2"]["logging"]["filename"] = "m2_monitoring.jsonl"
        self.config.setdefault("m4", {}).setdefault("logger", {})["path"] = str(self.output_dir / "m4_decisions.jsonl")

        self.m1 = M1Module(str(self.config_path))
        self.m2 = SystemMonitor(self.config)
        self.m3 = PredictorManager(self.config, self.project_root)
        self.m4 = M4Controller(
            config=self.config,
            system_monitor=self.m2,
            predictor_manager=self.m3,
            decision_mode=decision_mode,
            force_route=force_route,
        )

        edge_path = self._resolve_model_path(
            self.edge_cfg.get("model"),
            ["models/detector/AD1v2_int7.npz", "AD1v2_int7.npz"],
        )
        self.edge_detector = EdgeINT7Detector(edge_path)
        self.client = CloudClient(self.network_cfg.get("host", "10.10.0.2"), int(self.network_cfg.get("port", 5050)), float(self.network_cfg.get("timeout_s", 30)))

        from .network_monitor import NetworkMonitor
        self.network_monitor = NetworkMonitor(self.client, self.m2, self.network_cfg)

        # The M2 event counters and the actual worker pools must describe
        # the same execution capacity, otherwise its queue state is misleading.
        self.edge_workers = int(self.edge_cfg.get("workers", self.m2.edge_workers))
        self.cloud_workers = int(self.cloud_cfg.get("workers", self.m2.cloud_workers))
        if self.edge_workers != self.m2.edge_workers:
            raise ValueError("m5.edge.workers must equal m2.edge.workers")
        if self.cloud_workers != self.m2.cloud_workers:
            raise ValueError("m5.cloud.workers must equal m2.cloud.workers")

        self.edge_queue_capacity = int(self.edge_cfg.get("queue_size", self.m2.edge_queue_capacity))
        self.cloud_queue_capacity = int(self.cloud_cfg.get("queue_size", self.m2.cloud_queue_capacity))
        self.uplink_workers = int(self.network_cfg.get("uplink_workers", self.cloud_workers))
        if min(self.edge_queue_capacity, self.cloud_queue_capacity, self.uplink_workers) < 1:
            raise ValueError("M5 queue capacities and uplink_workers must be >= 1")

        if self.edge_queue_capacity != self.m2.edge_queue_capacity:
            raise ValueError("m5.edge.queue_size must equal m2.edge.queue_capacity")

        if self.cloud_queue_capacity != self.m2.cloud_queue_capacity:
            raise ValueError("m5.cloud.queue_size must equal m2.cloud.queue_capacity")

        self.cloud_response_target_bytes = int(
            round(float(self.config.get("m4", {}).get("policy", {}).get("cloud_response_bytes", 128)))
        )

        self.ingress = queue.Queue(maxsize=int(self.config.get("m1", {}).get("ingress", {}).get("queue_capacity", 1000)))
        self.edge_queue: queue.Queue = queue.Queue(maxsize=self.edge_queue_capacity)
        self.uplink_queue: queue.Queue = queue.Queue(maxsize=max(self.cloud_queue_capacity, self.m2.cloud_max_outstanding))

        self.producer_done = threading.Event()
        self.stop_workers = object()
        self.records_lock = threading.RLock()
        self.records_by_id: dict[str, dict[str, Any]] = {}
        self.thread_errors: list[str] = []
        self.inflight_lock = threading.RLock()
        self.inflight_tasks: dict[str, M5Task] = {}
        self.watchdog_stop = threading.Event()
        self.run_start_mono = 0.0

    def _resolve_model_path(self, configured: str | None, fallbacks: list[str]) -> Path:
        candidates: list[Path] = []
        if configured:
            raw = Path(str(configured)).expanduser()
            candidates.append(raw)
            if not raw.is_absolute():
                candidates.append(self.project_root / raw)
        candidates.extend(self.project_root / p for p in fallbacks)
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate.resolve()
            except OSError:
                pass
        raise FileNotFoundError(
            "Could not resolve detector model. Checked: " + "; ".join(str(p) for p in candidates)
        )

    def warmup(self) -> None:
        """Load/prime detectors and predictors BEFORE M1 starts the deadline clock."""
        import math

        expected_version = self.config["m1"]["input"]["preprocessing_version"]

        # --------------------------------------------------
        # 1. Local Edge detector warmup
        # --------------------------------------------------

        vector = np.zeros(
            len(FEATURE_COLUMNS),
            dtype=np.float32,
        )

        edge_probability = float(
            self.edge_detector.predict_proba_one(vector)
        )

        if not (
            math.isfinite(edge_probability)
            and 0.0 <= edge_probability <= 1.0
        ):
            raise RuntimeError("Invalid Edge warmup prediction")

        print("[M5] Edge detector warmup: PASS", flush=True)

        # --------------------------------------------------
        # 2. Cloud health and configuration validation
        # --------------------------------------------------

        info = self.client.call({"op": "health"})[0]

        if info.get("status") != "ok":
            raise RuntimeError("Cloud health check failed")

        print("[M5] Cloud health: PASS", flush=True)

        if info.get("preprocessing_version") != expected_version:
            raise ValueError("Cloud preprocessing_version mismatch")

        print("[M5] Preprocessing version: PASS", flush=True)

        if (
            info.get("workers") != self.cloud_workers
            or info.get("queue_capacity") != self.cloud_queue_capacity
        ):
            raise ValueError("Remote Cloud capacity differs from Edge config")

        print("[M5] Cloud capacity: PASS", flush=True)

        if not self.m2.update_cloud_telemetry(info["telemetry"]):
            raise RuntimeError("Initial Cloud telemetry was not accepted")

        # --------------------------------------------------
        # 3. Active network-only RTT probe
        # --------------------------------------------------

        self.network_monitor.once()

        # --------------------------------------------------
        # 4. Real TCP inference warmup
        #
        # Startup measurement only.
        # Do not register a workload arrival or dispatch.
        # --------------------------------------------------

        warm_id = f"{self.run_id}-cloud-warmup"

        payload = {
            "request_id": warm_id,
            "preprocessing_version": expected_version,
            "remaining_deadline_ms": "60000.000",
            "x": vector.tolist(),
        }

        reply, tx, rx, elapsed, _ = self.client.call(payload)

        if reply.get("request_id") != warm_id:
            raise RuntimeError("Cloud warmup response ID mismatch")

        if reply.get("status") != "ok":
            raise RuntimeError(
                f"Cloud inference warmup failed: {reply.get('error')}"
            )

        prediction = reply.get("prediction")

        if prediction not in (0, 1):
            raise RuntimeError("Invalid Cloud warmup prediction")

        probability = float(reply["probability_attack"])

        if not (
            math.isfinite(probability)
            and 0.0 <= probability <= 1.0
        ):
            raise RuntimeError("Invalid Cloud warmup probability")

        if not self.m2.update_cloud_telemetry(reply["telemetry"]):
            raise RuntimeError("Cloud warmup telemetry was not accepted")

        # Mark the transaction as an active startup
        # measurement rather than a passive workload sample.
        #
        # Initialize measured effective application goodput.

        accepted = self.m2.on_network_transfer(
            tx,
            rx,
            edge_round_trip_ms=elapsed,
            cloud_residence_ms=reply["cloud_residence_ms"],
            success=True,
            request_id=warm_id,
            source="active",
            update_goodput=True,
        )

        if not accepted:
            raise RuntimeError("Invalid Cloud warmup network measurement")

        print("[M5] Cloud inference warmup: PASS", flush=True)

        # --------------------------------------------------
        # 5. Validate measured M2 state
        # --------------------------------------------------

        self.m2.sample_once()

        ready_state = self.m2.get_state()
        ready_routes = self.m2.route_status()

        if not ready_state.get("cloud_service_ok"):
            raise RuntimeError("Cloud service is not ready")

        if not ready_state.get("cloud_telemetry_ok"):
            raise RuntimeError("Cloud telemetry is not ready")

        if ready_state.get("q_c_is_proxy") is not False:
            raise RuntimeError("Exact Cloud queue telemetry is required")

        if not ready_routes.get("edge_available"):
            raise RuntimeError("Edge route is not available at startup")

        if not ready_routes.get("cloud_available"):
            raise RuntimeError("Cloud route is not available at startup")

        if int(ready_state["n_c"]) != 0:
            raise RuntimeError("Unexpected Cloud outstanding requests at startup")

        age = float(ready_state["h_c_ms"])

        if not (
            math.isfinite(age)
            and 0.0 <= age <= self.m2.max_cloud_telemetry_age_ms
        ):
            raise RuntimeError("Cloud telemetry is stale")

        rtt = float(ready_state["rtt_ms"])
        tau = float(ready_state["tau_hat_bps"])

        if ready_state.get("rtt_source") not in (
            "measured",
            "measured_ema",
        ):
            raise RuntimeError("Network RTT has not been measured")

        if not math.isfinite(rtt) or rtt <= 0.0:
            raise RuntimeError("Invalid measured RTT")

        if not math.isfinite(tau) or tau <= 0.0:
            raise RuntimeError("Invalid measured goodput")

        print("[M5] Cloud telemetry: PASS", flush=True)
        print(f"[M5] Network RTT: {rtt:.6f} ms", flush=True)
        print(f"[M5] Effective goodput: {tau:.3f} bps", flush=True)
        print("[M5] Network measurement: PASS", flush=True)

        feature_dict = {name: 0.0 for name in FEATURE_COLUMNS}
        state = self.m2.get_state()
        # Several calls absorb lazy sklearn/joblib/predictor initialization.
        for _ in range(2):
            self.m3.predict(
                flow_features=feature_dict,
                system_state=state,
                request_size_bytes=1400,
            )

        print("[M5] M3 predictor warmup: PASS", flush=True)

        # Run the policy once with a non-workload request. It is deliberately
        # not registered as an M2 arrival and is not included in run metrics.
        now = time.perf_counter()
        warm_request = FlowRequest(
            request_id="M5-WARMUP-NOT-A-REAL-REQUEST",
            x=np.zeros(len(FEATURE_COLUMNS), dtype=np.float32),
            deadline_budget_ms=60000.0,
            t0_mono=now - 0.001,
            deadline_at_mono=now - 0.001 + 60.0,
            true_label=None,
            is_synthetic=True,
        )
        previous_logger = self.m4.logger
        self.m4.logger = None
        try:
            warm_decision = self.m4.decide(
                warm_request,
                system_state=self.m2.get_state(),
                route_status=self.m2.route_status(),
            )

            if warm_decision.error:
                raise RuntimeError(
                    f"M4 warmup failed: {warm_decision.error}"
                )

            print("[M5] M4 policy warmup: PASS", flush=True)

        finally:
            self.m4.logger = previous_logger

    @staticmethod
    def _candidate_value(decision: Decision, route: str, field_name: str) -> Any:
        candidate = (decision.candidates or {}).get(route)
        if candidate is None:
            return None
        if isinstance(candidate, dict):
            return candidate.get(field_name)
        return getattr(candidate, field_name, None)

    def _make_record(self, request: FlowRequest, decision: Decision, state: dict[str, Any], decision_start: float, decision_end: float) -> dict[str, Any]:
        ctx = dict(decision.decision_context or {})
        return {
            "run_id": self.run_id,
            "request_id": request.request_id,
            "source_row_index": request.source_row_index,
            "is_synthetic": bool(request.is_synthetic),
            "t0_mono": float(request.t0_mono),
            "td_mono": float(decision_end),
            "decision_start_mono": float(decision_start),
            "decision_elapsed_ms": max(0.0, (decision_end - decision_start) * 1000.0),
            "deadline_budget_ms": float(request.deadline_budget_ms),
            "deadline_remaining_at_decision_ms": float(request.remaining_deadline_ms(decision_end)),
            "preprocessing_version": request.preprocessing_version,
            "true_label": request.true_label,
            "route": decision.action_name,
            "action_id": decision.action_id,
            "decision_reason": decision.reason,
            "decision_error": decision.error,
            "risk_edge": self._candidate_value(decision, "edge", "risk_score"),
            "risk_cloud": self._candidate_value(decision, "cloud", "risk_score"),
            "q95_edge_ms": self._candidate_value(decision, "edge", "latency_p95_ms"),
            "q95_cloud_ms": self._candidate_value(decision, "cloud", "latency_p95_ms"),
            "edge_deadline_feasible": self._candidate_value(decision, "edge", "deadline_feasible"),
            "cloud_deadline_feasible": self._candidate_value(decision, "cloud", "deadline_feasible"),
            "edge_cost": self._candidate_value(decision, "edge", "total_cost"),
            "cloud_cost": self._candidate_value(decision, "cloud", "total_cost"),
            "dispatch_mono": None,
            "result_mono": None,
            "dispatch_to_response_ms": None,
            "total_latency_ms": None,
            "prediction": None,
            "probability_attack": None,
            "response_bytes": 0,
            "request_bytes": int(request.b_i),
            "transmitted_bytes": 0,
            "status": "decision_pending",
            "deadline_met": False,
            "m2_state_at_decision": state,
            "m4_decision": decision.to_dict(),
        }

    def _register_record(self, record: dict[str, Any]) -> None:
        with self.records_lock:
            self.records_by_id[record["request_id"]] = record

    def _finalize(self, task: M5Task, *, status: str, prediction: int | None = None,
                  probability: float | None = None, response_bytes: int = 0,
                  result_mono: float | None = None, error: str | None = None,
                  network_bytes: int = 0, cloud_residence_ms: float | None = None) -> None:
        req = task.request
        now = result_mono if result_mono is not None else time.perf_counter()
        total_ms = max(0.0, (now - req.t0_mono) * 1000.0)
        dispatch_ms = None
        if task.dispatch_mono > 0 and result_mono is not None:
            dispatch_ms = max(0.0, (now - task.dispatch_mono) * 1000.0)
        deadline_met = bool(prediction is not None and now <= req.deadline_at_mono)

        with self.inflight_lock:
            rec = task.record
            # A complete response received after the deadline is a timeout event
            # from the requester perspective, even if the worker returns later.
            if result_mono is not None:
                if result_mono > req.deadline_at_mono:
                    rec["timeout_observed_before_result"] = True

                    if rec.get("timeout_at_mono") is None:
                        rec["timeout_at_mono"] = req.deadline_at_mono

                    rec["status_at_deadline"] = "timeout"

                elif prediction is not None:
                    # A result received on time remains on time even
                    # if the worker was delayed before finalization.
                    rec["timeout_observed_before_result"] = False
                    rec.pop("timeout_at_mono", None)
                    rec.pop("status_at_deadline", None)
            if prediction is not None and status not in {"error", "dispatch_error", "dropped"}:
                status = "on_time" if deadline_met else "late_completed"

            rec.update({
                "result_mono": float(now) if result_mono is not None else None,
                "dispatch_to_response_ms": dispatch_ms,
                "total_latency_ms": total_ms if result_mono is not None else None,
                "prediction": prediction,
                "probability_attack": probability,
                "response_bytes": int(response_bytes),
                "transmitted_bytes": int(network_bytes),
                "status": status,
                "deadline_met": deadline_met,
                "deadline_miss": not deadline_met,
                "error": error,
                "cloud_residence_ms": cloud_residence_ms,
                "completed_after_timeout": bool(rec.get("timeout_observed_before_result", False) and result_mono is not None),
            })
            self.inflight_tasks.pop(req.request_id, None)

        # Only complete dispatch -> response measurements are valid M3
        # training observations. Late-but-complete responses are retained.
        if prediction is not None and dispatch_ms is not None:
            route = "cloud" if rec["route"] == "cloud" else "edge"
            try:
                self.m3.record_latency_observation(
                    request_id=req.request_id,
                    route=route,
                    flow_features=req.feature_dict,
                    system_state=task.state_snapshot,
                    request_size_bytes=int(req.b_i),
                    actual_latency_ms=float(dispatch_ms),
                    measurement_complete=True,
                    measurement_scope="dispatch_to_edge_response",
                    status="completed" if deadline_met else "completed_late",
                    response_size_bytes=int(response_bytes),
                    deadline_met=deadline_met,
                    run_id=self.run_id,
                    scenario_id="m5_runtime",
                    dispatch_order=None,
                    dispatch_time_utc=datetime.now(timezone.utc).isoformat(),
                    extra={"total_latency_ms": total_ms, "deadline_budget_ms": req.deadline_budget_ms},
                )
            except Exception as exc:  # feedback must not crash the execution plane
                rec["feedback_error"] = repr(exc)

    def _record_drop(self, request: FlowRequest, record: dict[str, Any], status: str, reason: str,
                     node: str | None = None, was_queued: bool = False,
                     cloud_terminal: bool = True) -> None:
        self.m2.on_drop(
            node=node,
            request_id=request.request_id,
            was_queued=was_queued,
            cloud_terminal=cloud_terminal,
        )
        with self.inflight_lock:
            self.inflight_tasks.pop(request.request_id, None)
            record.update({
                "status": status,
                "decision_reason": reason,
                "result_mono": time.perf_counter(),
                "deadline_miss": True,
                "deadline_met": False,
                "error": reason,
            })

    def _edge_worker(self) -> None:
        while True:
            task = self.edge_queue.get()
            try:
                if task is self.stop_workers:
                    return
                assert isinstance(task, M5Task)
                req = task.request

                # Expired requests must not consume an Edge worker.
                # M2 has already registered this request in the queue.
                if req.remaining_deadline_ms(time.perf_counter()) <= 0:
                    self._record_drop(
                        req,
                        task.record,
                        "dropped",
                        "expired_before_edge_inference",
                        node="edge",
                        was_queued=True,
                    )
                    continue

                started = self.m2.on_start("edge", req.request_id)
                if not started:
                    self._finalize(task, status="error", error="M2 rejected edge worker-start event")
                    continue
                start = time.perf_counter()
                try:
                    probability = self.edge_detector.predict_proba_one(req.x)
                    prediction = int(probability >= 0.5)
                    service_ms = (time.perf_counter() - start) * 1000.0
                    self.m2.on_complete("edge", service_ms, req.request_id)
                    self._finalize(
                        task,
                        status="completed",
                        prediction=prediction,
                        probability=probability,
                        response_bytes=0,
                        result_mono=time.perf_counter(),
                    )
                except Exception as exc:
                    service_ms = (time.perf_counter() - start) * 1000.0
                    self.m2.on_complete("edge", service_ms, req.request_id)
                    self._finalize(task, status="error", error=repr(exc))
            except Exception as exc:
                with self.records_lock:
                    self.thread_errors.append(f"edge worker: {exc!r}")
            finally:
                self.edge_queue.task_done()

    def _uplink_worker(self) -> None:
        while True:
            task = self.uplink_queue.get()

            try:
                if task is self.stop_workers:
                    self.client.close_current()
                    return

                req = task.request

                # Reservation exists, but no network send yet.
                if req.remaining_deadline_ms(time.perf_counter()) <= 0:
                    self._record_drop(
                        req,
                        task.record,
                        "dropped",
                        "expired_before_send",
                        node="cloud",
                        cloud_terminal=True,
                    )
                    continue

                # Refresh the remaining deadline before transmission.
                try:
                    task.request_body = req.to_m5_bytes(
                        req.remaining_deadline_ms(time.perf_counter())
                    )

                except Exception as exc:
                    self._record_drop(
                        req,
                        task.record,
                        "dispatch_error",
                        f"uplink_serialization_failed:{exc!r}",
                        node="cloud",
                        cloud_terminal=True,
                    )
                    continue

                if req.remaining_deadline_ms(time.perf_counter()) <= 0:
                    self._record_drop(
                        req,
                        task.record,
                        "dropped",
                        "expired_after_uplink_serialization",
                        node="cloud",
                        cloud_terminal=True,
                    )
                    continue

                # --------------------------------------------------
                # PHASE 1: TCP transaction
                # --------------------------------------------------

                try:
                    response, sent, received, elapsed, result_mono = (
                        self.client.exchange(task.request_body)
                    )

                except CloudTransportError as exc:
                    definitely_unsent = (
                        not exc.request_may_have_been_sent
                    )

                    task.record.update({
                        "transport_stage": exc.stage,
                        "transport_success": False,
                        "request_may_have_been_sent": (
                            exc.request_may_have_been_sent
                        ),
                        "response_frame_received": (
                            exc.response_received
                        ),
                        "cloud_terminal_confirmed": False,
                        "cloud_remote_state_unknown": (
                            not definitely_unsent
                        ),
                    })

                    # Frame validation failure is local, not a
                    # network transfer attempt.
                    if exc.stage != "validate":
                        self.m2.on_network_transfer(
                            0,
                            0,
                            edge_round_trip_ms=None,
                            cloud_residence_ms=None,
                            success=False,
                            request_id=req.request_id,
                        )

                    self._record_drop(
                        req,
                        task.record,
                        "timeout" if exc.is_timeout else "dispatch_error",
                        repr(exc),
                        node="cloud",
                        cloud_terminal=definitely_unsent,
                    )
                    continue

                except Exception as exc:
                    # Unexpected exchange failure: remote state
                    # cannot safely be inferred.
                    task.record.update({
                        "transport_stage": "unknown",
                        "transport_success": False,
                        "cloud_terminal_confirmed": False,
                        "cloud_remote_state_unknown": True,
                    })

                    self.m2.on_network_transfer(
                        0,
                        0,
                        edge_round_trip_ms=None,
                        cloud_residence_ms=None,
                        success=False,
                        request_id=req.request_id,
                    )

                    self._record_drop(
                        req,
                        task.record,
                        "timeout" if isinstance(exc, TimeoutError)
                        else "dispatch_error",
                        repr(exc),
                        node="cloud",
                        cloud_terminal=False,
                    )
                    continue

                # --------------------------------------------------
                # PHASE 2: Validate response identity
                # --------------------------------------------------

                if (
                    not isinstance(response, dict)
                    or response.get("request_id") != req.request_id
                ):
                    self.client.close_current()

                    task.record.update({
                        "transport_stage": "response_validation",
                        "transport_success": False,
                        "response_frame_received": True,
                        "cloud_terminal_confirmed": False,
                        "cloud_remote_state_unknown": True,
                    })

                    self.m2.on_network_transfer(
                        0,
                        0,
                        edge_round_trip_ms=None,
                        cloud_residence_ms=None,
                        success=False,
                        request_id=req.request_id,
                    )

                    self._record_drop(
                        req,
                        task.record,
                        "dispatch_error",
                        "cloud_response_id_mismatch",
                        node="cloud",
                        cloud_terminal=False,
                    )
                    continue

                # Matching response confirms remote termination,
                # including a response reporting execution failure.
                self.m2.on_cloud_terminal(req.request_id)

                task.record.update({
                    "transport_stage": "completed",
                    "transport_success": True,
                    "request_may_have_been_sent": True,
                    "response_frame_received": True,
                    "cloud_terminal_confirmed": True,
                    "cloud_remote_state_unknown": False,
                })

                # --------------------------------------------------
                # PHASE 3: Network accounting
                # --------------------------------------------------

                try:
                    residence = float(response["cloud_residence_ms"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    residence = None

                # Preserve existing byte-count convention for now.
                timing_valid = self.m2.on_network_transfer(
                    sent,
                    received,
                    edge_round_trip_ms=elapsed,
                    cloud_residence_ms=residence,
                    success=True,
                    request_id=req.request_id,
                )

                task.record["network_timing_valid"] = bool(timing_valid)

                if timing_valid and residence is not None:
                    task.record["rtt_ms"] = max(
                        0.0,
                        elapsed - residence,
                    )

                # --------------------------------------------------
                # PHASE 4: Telemetry and execution result
                # --------------------------------------------------

                try:
                    self.m2.update_cloud_telemetry(
                        response["telemetry"]
                    )
                    task.record["remote_telemetry"] = response.get(
                        "telemetry"
                    )

                except Exception as exc:
                    task.record["telemetry_error"] = repr(exc)

                if response.get("status") != "ok":
                    self._record_drop(
                        req,
                        task.record,
                        "dispatch_error",
                        str(response.get("error", "remote failure")),
                        node="cloud",
                        cloud_terminal=False,
                    )
                    continue

                # Validate result fields separately from transport.
                try:
                    prediction = int(response["prediction"])
                    probability = float(
                        response["probability_attack"]
                    )

                    if prediction not in (0, 1):
                        raise ValueError("Invalid Cloud prediction")

                    if not 0.0 <= probability <= 1.0:
                        raise ValueError("Invalid Cloud probability")

                    if residence is None:
                        raise ValueError("Missing Cloud residence time")

                except Exception as exc:
                    self._record_drop(
                        req,
                        task.record,
                        "dispatch_error",
                        f"cloud_result_validation_failed:{exc!r}",
                        node="cloud",
                        cloud_terminal=False,
                    )
                    continue

                self._finalize(
                    task,
                    status="completed",
                    prediction=prediction,
                    probability=probability,
                    response_bytes=received,
                    result_mono=result_mono,
                    network_bytes=sent + received,
                    cloud_residence_ms=residence,
                )

            except Exception as exc:
                with self.records_lock:
                    self.thread_errors.append(
                        f"remote worker: {exc!r}"
                    )

            finally:
                self.uplink_queue.task_done()

    def _deadline_watchdog(self) -> None:
        """Mark a deadline timeout without pretending the remote job stopped.

        A Cloud task remains in M2 n_c and in this in-flight table until its
        response returns or a terminal failure is observed. A late response
        later changes the final status to late_completed while preserving
        timeout_observed_before_result=True in the audit record.
        """
        while not self.watchdog_stop.wait(0.002):
            now = time.perf_counter()
            with self.inflight_lock:
                for request_id, task in list(self.inflight_tasks.items()):
                    if (
                        now >= task.request.deadline_at_mono
                        and not task.record.get("timeout_observed_before_result", False)
                    ):
                        task.record["timeout_observed_before_result"] = True
                        task.record["timeout_at_mono"] = now
                        task.record["status_at_deadline"] = "timeout"

    def _producer(self, *, max_requests: int | None, pace: bool | None) -> None:
        try:
            for req in self.m1.iter_requests(max_requests=max_requests, pace=pace):
                self.m2.on_arrival(req.request_id)
                try:
                    self.ingress.put_nowait(req)
                except queue.Full:
                    self.m2.on_drop(request_id=req.request_id)
                    self._register_record({
                        "run_id": self.run_id,
                        "request_id": req.request_id,
                        "source_row_index": req.source_row_index,
                        "true_label": req.true_label,
                        "t0_mono": req.t0_mono,
                        "deadline_budget_ms": req.deadline_budget_ms,
                        "route": "none",
                        "status": "ingress_drop",
                        "deadline_met": False,
                        "deadline_miss": True,
                        "result_mono": time.perf_counter(),
                        "error": "m1_ingress_queue_full",
                        "is_synthetic": req.is_synthetic,
                    })
        except Exception as exc:
            with self.records_lock:
                self.thread_errors.append(f"M1 producer: {exc!r}")
        finally:
            self.producer_done.set()

    def _dispatcher(self) -> None:
        while not self.producer_done.is_set() or not self.ingress.empty():
            try:
                req = self.ingress.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                decision_start = time.perf_counter()
                state = self.m2.get_state()
                decision = self.m4.decide(
                    req,
                    system_state=state,
                    route_status=self.m2.route_status(),
                )
                decision_end = time.perf_counter()
                record = self._make_record(req, decision, state, decision_start, decision_end)
                self._register_record(record)
                task = M5Task(
                    request=req,
                    record=record,
                    decision=decision,
                    state_snapshot=state,
                )

                if decision.action == Action.REJECT:
                    self._record_drop(req, record, "rejected", decision.reason)
                    continue

                # M4 may have returned a valid action shortly before
                # the request deadline expired.
                if req.remaining_deadline_ms(time.perf_counter()) <= 0:
                    self._record_drop(
                        req,
                        record,
                        "dropped",
                        "expired_after_m4_before_dispatch",
                    )
                    continue

                task.dispatch_mono = time.perf_counter()
                with self.inflight_lock:
                    self.inflight_tasks[req.request_id] = task
                record["dispatch_mono"] = task.dispatch_mono

                if decision.action == Action.EDGE:
                    if not self.m2.on_enqueue("edge", req.request_id):
                        self._record_drop(req, record, "dropped", "edge_queue_registration_failed")
                        continue
                    try:
                        self.edge_queue.put_nowait(task)
                    except queue.Full:
                        self._record_drop(
                            req, record, "dropped", "edge_queue_full",
                            node="edge", was_queued=True,
                        )
                elif decision.action == Action.CLOUD:
                    current_outstanding = int(self.m2.summary().get("cloud_outstanding", 0))
                    if current_outstanding >= self.m2.cloud_max_outstanding:
                        self._record_drop(req, record, "dropped", "cloud_outstanding_limit")
                        continue
                    # Serialize before reserving Cloud outstanding.
                    # A local serialization failure must not increase n_c.
                    try:
                        remaining = req.remaining_deadline_ms(
                            time.perf_counter()
                        )
                        task.request_body = req.to_m5_bytes(remaining)
                        record["request_bytes"] = len(task.request_body)
                    except Exception as exc:
                        self._record_drop(
                            req,
                            record,
                            "dispatch_error",
                            f"cloud_serialization_failed:{exc!r}",
                            node="cloud",
                            cloud_terminal=False,
                        )
                        continue

                    # Serialization itself consumes deadline budget.
                    if req.remaining_deadline_ms(time.perf_counter()) <= 0:
                        self._record_drop(
                            req,
                            record,
                            "dropped",
                            "expired_before_cloud_registration",
                            node="cloud",
                            cloud_terminal=False,
                        )
                        continue

                    if not self.m2.on_cloud_dispatch(req.request_id):
                        self._record_drop(
                            req,
                            record,
                            "dropped",
                            "cloud_dispatch_registration_failed",
                        )
                        continue

                    try:
                        self.uplink_queue.put_nowait(task)
                    except queue.Full:
                        self._record_drop(
                            req, record, "dropped", "uplink_queue_full",
                            node="cloud", was_queued=False, cloud_terminal=True,
                        )
                else:
                    self._record_drop(req, record, "error", f"unsupported_action:{decision.action}")
            except Exception as exc:
                self.m2.on_drop(request_id=getattr(req, "request_id", None))
                with self.records_lock:
                    self.thread_errors.append(f"M4 dispatcher ({getattr(req, 'request_id', '?')}): {exc!r}")
                if getattr(req, "request_id", None) not in self.records_by_id:
                    self._register_record({
                        "run_id": self.run_id,
                        "request_id": getattr(req, "request_id", "unknown"),
                        "true_label": getattr(req, "true_label", None),
                        "status": "error",
                        "deadline_met": False,
                        "deadline_miss": True,
                        "error": repr(exc),
                        "route": "none",
                    })
            finally:
                self.ingress.task_done()

    # ------------------------------------------------------------------
    # Metrics and outputs
    # ------------------------------------------------------------------

    @staticmethod
    def _percentile(values: list[float], percentile: float) -> float | None:
        if not values:
            return None
        return float(np.percentile(np.asarray(values, dtype=np.float64), percentile))

    @staticmethod
    def _classification_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
        labelled = [r for r in rows if r.get("true_label") in (0, 1) and r.get("prediction") in (0, 1)]
        if not labelled:
            return {"n": 0, "accuracy": None, "precision": None, "recall": None,
                    "f1": None, "fnr": None, "fpr": None, "tn": 0, "fp": 0, "fn": 0, "tp": 0}
        y = np.asarray([int(r["true_label"]) for r in labelled], dtype=np.int64)
        p = np.asarray([int(r["prediction"]) for r in labelled], dtype=np.int64)
        tn = int(np.sum((y == 0) & (p == 0)))
        fp = int(np.sum((y == 0) & (p == 1)))
        fn = int(np.sum((y == 1) & (p == 0)))
        tp = int(np.sum((y == 1) & (p == 1)))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        return {
            "n": len(labelled),
            "accuracy": (tp + tn) / len(labelled),
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "fnr": fn / (fn + tp) if fn + tp else None,
            "fpr": fp / (fp + tn) if fp + tn else None,
            "tn": tn, "fp": fp, "fn": fn, "tp": tp,
        }

    def _build_summary(self, rows: list[dict[str, Any]], m1_summary: dict[str, Any], m2_summary: dict[str, Any]) -> dict[str, Any]:
        # M1 emissions are the workload denominator.
        # M5 records are independently reconciled against it.
        offered = int(m1_summary["requests_emitted"])
        m2_arrivals = int(m2_summary["total_arrivals"])
        recorded = len(rows)

        if offered < 0 or m2_arrivals < 0:
            raise ValueError("Negative workload counters")

        completed = [
            r for r in rows
            if r.get("status") in {"on_time", "late_completed"}
            and r.get("prediction") in (0, 1)
        ]
        on_time = [
            r for r in completed
            if r.get("status") == "on_time"
        ]
        attacks = [r for r in rows if r.get("true_label") == 1]
        tar = (
            sum(1 for r in attacks if r.get("prediction") == 1 and r.get("status") == "on_time") / len(attacks)
            if attacks else None
        )
        ti_values = [float(r["total_latency_ms"]) for r in completed if r.get("total_latency_ms") is not None]
        dispatch_values = [float(r["dispatch_to_response_ms"]) for r in completed if r.get("dispatch_to_response_ms") is not None]
        cloud_rows = [r for r in completed if r.get("route") == "cloud"]
        edge_rows = [r for r in completed if r.get("route") == "edge"]

        exceedance: dict[str, Any] = {}
        for route, route_rows in (("edge", edge_rows), ("cloud", cloud_rows)):
            valid = [r for r in route_rows if r.get("dispatch_to_response_ms") is not None and r.get(f"q95_{route}_ms") is not None]
            count = sum(
                float(r["dispatch_to_response_ms"]) > float(r[f"q95_{route}_ms"])
                for r in valid
            )
            exceedance[route] = {
                "n_observed_complete": len(valid),
                "n_exceed": int(count),
                "exceedance_rate": count / len(valid) if valid else None,
                "timeouts_or_incomplete": sum(1 for r in rows if r.get("route") == route and r.get("prediction") is None),
            }

        n_cloud = sum(1 for r in rows if r.get("route") == "cloud")
        n_edge = sum(1 for r in rows if r.get("route") == "edge")
        n_reject = sum(1 for r in rows if r.get("status") == "rejected")
        n_drop = sum(1 for r in rows if r.get("status") in {"dropped", "ingress_drop", "dispatch_error"})
        n_late = sum(1 for r in rows if r.get("status") == "late_completed")
        n_error = sum(1 for r in rows if r.get("status") == "error")
        n_timeout_observed = sum(1 for r in rows if r.get("timeout_observed_before_result"))
        n_late_after_timeout = sum(1 for r in rows if r.get("completed_after_timeout"))
        total_bytes = sum(int(r.get("transmitted_bytes") or 0) for r in rows)

        summary = {
            "run_id": self.run_id,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "mode": "synthetic_smoke" if any(r.get("is_synthetic") for r in rows) else "csv_or_mixed",
            "offered_requests": offered,
            "m1": m1_summary,
            "m2": m2_summary,
            "routes": {"edge": n_edge, "cloud": n_cloud, "rejected": n_reject, "dropped": n_drop, "late_completed": n_late, "errors": n_error},
            "deadline_events": {"timeouts_observed_before_result": n_timeout_observed, "late_responses_after_timeout": n_late_after_timeout},
            "offload_ratio": n_cloud / offered if offered else None,
            "edge_ratio": n_edge / offered if offered else None,
            "result_coverage": len(completed) / offered if offered else None,
            "on_time_rate": len(on_time) / offered if offered else None,
            "DMR": 1.0 - (len(on_time) / offered) if offered else None,
            "TAR": tar,
            "attack_requests_in_denominator": len(attacks),
            "classification_on_all_completed_results": self._classification_metrics(completed),
            "classification_on_on_time_results": self._classification_metrics(on_time),
            "total_latency_ms": {
                "n": len(ti_values),
                "mean": float(np.mean(ti_values)) if ti_values else None,
                "p95": self._percentile(ti_values, 95),
                "p99": self._percentile(ti_values, 99),
            },
            "dispatch_to_response_ms": {
                "n": len(dispatch_values),
                "mean": float(np.mean(dispatch_values)) if dispatch_values else None,
                "p95": self._percentile(dispatch_values, 95),
                "p99": self._percentile(dispatch_values, 99),
            },
            "latency_predictor_exceedance": exceedance,
            "application_bytes_transferred": total_bytes,
            "average_transferred_bytes_per_offered_request": total_bytes / offered if offered else None,
            "cloud_response_size_target_bytes": self.cloud_response_target_bytes,
            "thread_errors": list(self.thread_errors),
        }

        # --------------------------------------------------
        # Explicit workload accounting
        # --------------------------------------------------

        ingress_dropped = sum(
            r.get("status") == "ingress_drop"
            for r in rows
        )

        admitted = offered - ingress_dropped

        request_ids = [
            r.get("request_id")
            for r in rows
        ]

        valid_request_ids = [
            value for value in request_ids
            if isinstance(value, str) and value
        ]

        unique_ids = len(set(valid_request_ids))

        missing_ids = recorded - len(valid_request_ids)

        duplicate_ids = (
            len(valid_request_ids) - unique_ids
        )

        missing_records = max(0, offered - recorded)
        excess_records = max(0, recorded - offered)

        summary["request_accounting"] = {
            "offered": offered,
            "admitted": admitted,
            "ingress_dropped": ingress_dropped,
            "m1_emitted": offered,
            "m2_arrivals": m2_arrivals,
            "m5_records": recorded,
            "unique_request_ids": unique_ids,
            "missing_request_ids": missing_ids,
            "duplicate_request_ids": duplicate_ids,
            "missing_records": missing_records,
            "excess_records": excess_records,
            "admitted_count_basis":
                "m1_emitted_minus_recorded_ingress_drops",
        }

        # --------------------------------------------------
        # Policy decisions, independent of execution status
        # --------------------------------------------------

        decisions = {
            "edge": 0,
            "cloud": 0,
            "reject": 0,
            "no_decision": 0,
        }

        for row in rows:

            action_id = row.get("action_id")

            if action_id == 0:
                decisions["edge"] += 1
            elif action_id == 1:
                decisions["cloud"] += 1
            elif action_id == 2:
                decisions["reject"] += 1
            else:
                decisions["no_decision"] += 1

        decided = (
            decisions["edge"]
            + decisions["cloud"]
            + decisions["reject"]
        )

        def ratio(numerator, denominator):
            return (
                numerator / denominator
                if denominator > 0
                else None
            )

        summary["policy_decisions"] = {
            **decisions,
            "total_decisions": decided,
            "edge_ratio_of_offered": ratio(
                decisions["edge"], offered
            ),
            "cloud_ratio_of_offered": ratio(
                decisions["cloud"], offered
            ),
            "reject_ratio_of_offered": ratio(
                decisions["reject"], offered
            ),
            "cloud_ratio_of_decided": ratio(
                decisions["cloud"], decided
            ),
        }

        # --------------------------------------------------
        # Mutually exclusive execution outcomes
        # --------------------------------------------------

        outcomes = {
            "on_time": 0,
            "late_completed": 0,
            "rejected": 0,
            "ingress_drop": 0,
            "execution_drop": 0,
            "transport_timeout": 0,
            "dispatch_error": 0,
            "error": 0,
            "unfinished": 0,
            "unknown_status": 0,
        }

        status_mapping = {
            "on_time": "on_time",
            "late_completed": "late_completed",
            "rejected": "rejected",
            "ingress_drop": "ingress_drop",
            "dropped": "execution_drop",
            "timeout": "transport_timeout",
            "dispatch_error": "dispatch_error",
            "error": "error",
            "decision_pending": "unfinished",
            "dispatched": "unfinished",
        }

        raw_status_counts = {}

        for row in rows:

            status = row.get("status")

            status_key = (
                str(status)
                if status is not None
                else "<missing>"
            )

            raw_status_counts[status_key] = (
                raw_status_counts.get(status_key, 0) + 1
            )

            category = status_mapping.get(
                status,
                "unknown_status",
            )

            outcomes[category] += 1

        completed_count = len(completed)
        on_time_count = len(on_time)

        terminal_count = (
            recorded
            - outcomes["unfinished"]
            - outcomes["unknown_status"]
        )

        summary["execution_outcomes"] = {
            **outcomes,
            "completed": completed_count,
            "terminal_records": terminal_count,
            "recorded_outcomes": sum(outcomes.values()),
            "raw_status_counts": raw_status_counts,
        }

        # --------------------------------------------------
        # Ground-truth availability
        # --------------------------------------------------

        labelled = sum(
            row.get("true_label") in (0, 1)
            for row in rows
        )

        summary["label_coverage"] = {
            "labelled_records": labelled,
            "unlabelled_records": recorded - labelled,
            "labelled_completed": sum(
                row.get("true_label") in (0, 1)
                for row in completed
            ),
            "coverage_of_offered": ratio(
                labelled, offered
            ),
            "all_offered_labelled": (
                offered > 0
                and labelled == offered
                and recorded == offered
            ),
        }

        # --------------------------------------------------
        # Accounting checks
        # --------------------------------------------------

        checks = {
            "m1_equals_m2": offered == m2_arrivals,

            "m1_equals_m5": offered == recorded,

            "all_request_ids_present": missing_ids == 0,

            "request_ids_unique": duplicate_ids == 0,

            "admitted_nonnegative": admitted >= 0,

            "offered_partition": (
                offered == admitted + ingress_dropped
            ),

            "policy_partition": (
                sum(decisions.values()) == recorded
            ),

            "execution_partition": (
                sum(outcomes.values()) == recorded
            ),

            "completion_consistency": (
                completed_count
                == outcomes["on_time"]
                + outcomes["late_completed"]
            ),

            "deadline_flag_consistency": all(
                row.get("deadline_met") is (
                    row.get("status") == "on_time"
                )
                for row in rows
            ),

            "no_unfinished_records": (
                outcomes["unfinished"] == 0
            ),

            "no_unknown_status": (
                outcomes["unknown_status"] == 0
            ),
        }

        accounting_pass = all(checks.values())

        summary["accounting_checks"] = {
            **checks,
            "passed": accounting_pass,
            "failed_checks": [
                name
                for name, passed in checks.items()
                if not passed
            ],
        }

        # --------------------------------------------------
        # Correct input mode and legacy performance fields
        # --------------------------------------------------

        summary["mode"] = (
            "synthetic_smoke"
            if any(r.get("is_synthetic") for r in rows)
            else m1_summary.get("source_mode", "unknown")
        )

        summary["offload_ratio"] = ratio(
            decisions["cloud"], offered
        )

        summary["edge_ratio"] = ratio(
            decisions["edge"], offered
        )

        summary["result_coverage"] = ratio(
            completed_count, offered
        )

        summary["on_time_rate"] = ratio(
            on_time_count, offered
        )

        summary["DMR"] = (
            1.0 - on_time_count / offered
            if offered > 0
            else None
        )

        # Do not publish misleading workload-level rates
        # when the request accounting is inconsistent.
        if not accounting_pass:

            for key in (
                "offload_ratio",
                "edge_ratio",
                "result_coverage",
                "on_time_rate",
                "DMR",
                "TAR",
            ):
                summary[key] = None

        # Full-workload TAR requires complete ground truth.
        if not summary["label_coverage"]["all_offered_labelled"]:
            summary["TAR"] = None

        summary["metrics_valid"] = (
            accounting_pass
            and offered > 0
            and not self.thread_errors
        )

        # --------------------------------------------------
        # Latency statistics
        # --------------------------------------------------

        def finite_nonnegative(value):

            if value is None or isinstance(value, bool):
                return None

            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                return None

            if not np.isfinite(number) or number < 0.0:
                return None

            return number

        def duration_ms(row, start_key, end_key):

            start = finite_nonnegative(
                row.get(start_key)
            )

            end = finite_nonnegative(
                row.get(end_key)
            )

            if start is None or end is None:
                return None

            if end < start:
                return None

            return finite_nonnegative(
                (end - start) * 1000.0
            )

        def describe(values):

            valid = []

            for value in values:

                number = finite_nonnegative(value)

                if number is not None:
                    valid.append(number)

            if not valid:

                return {
                    "n": 0,
                    "min": None,
                    "mean": None,
                    "p50": None,
                    "p95": None,
                    "p99": None,
                    "max": None,
                }

            return {
                "n": len(valid),
                "min": float(min(valid)),
                "mean": float(np.mean(valid)),
                "p50": self._percentile(valid, 50),
                "p95": self._percentile(valid, 95),
                "p99": self._percentile(valid, 99),
                "max": float(max(valid)),
            }

        def field_stats(group, field):

            return describe(
                row.get(field)
                for row in group
            )

        def interval_stats(group, start, end):

            return describe(
                duration_ms(row, start, end)
                for row in group
            )

        decided_rows = [
            row for row in rows
            if row.get("action_id") in (0, 1, 2)
        ]

        dispatched_rows = [
            row for row in decided_rows
            if finite_nonnegative(
                row.get("dispatch_mono")
            ) is not None
        ]

        cloud_transactions = [
            row for row in rows
            if row.get("route") == "cloud"
            and row.get("transport_success") is True
        ]

        valid_network_rows = [
            row for row in cloud_transactions
            if row.get("network_timing_valid") is True
        ]

        latency = {
            "pre_decision_ms": interval_stats(
                decided_rows,
                "t0_mono",
                "decision_start_mono",
            ),

            "decision_overhead_ms": interval_stats(
                decided_rows,
                "decision_start_mono",
                "td_mono",
            ),

            "feature_ready_to_decision_ms": interval_stats(
                decided_rows,
                "t0_mono",
                "td_mono",
            ),

            "dispatch_preparation_ms": interval_stats(
                dispatched_rows,
                "td_mono",
                "dispatch_mono",
            ),

            "dispatch_to_response_ms": field_stats(
                completed,
                "dispatch_to_response_ms",
            ),

            "total_latency_ms": field_stats(
                completed,
                "total_latency_ms",
            ),

            "cloud_network_rtt_ms": field_stats(
                valid_network_rows,
                "rtt_ms",
            ),

            "cloud_residence_ms": field_stats(
                valid_network_rows,
                "cloud_residence_ms",
            ),
        }

        summary["latency_statistics"] = latency

        # Preserve legacy keys with expanded statistics.
        summary["total_latency_ms"] = (
            latency["total_latency_ms"]
        )

        summary["dispatch_to_response_ms"] = (
            latency["dispatch_to_response_ms"]
        )

        # --------------------------------------------------
        # Route-specific latency
        # --------------------------------------------------

        route_statistics = {}

        for route in ("edge", "cloud"):

            route_decisions = [
                row for row in decided_rows
                if row.get("route") == route
            ]

            route_completed = [
                row for row in completed
                if row.get("route") == route
            ]

            route_on_time = [
                row for row in route_completed
                if row.get("status") == "on_time"
            ]

            route_statistics[route] = {
                "selected": len(route_decisions),

                "completed": len(route_completed),

                "on_time": len(route_on_time),

                "late_completed": (
                    len(route_completed)
                    - len(route_on_time)
                ),

                "completion_rate_of_selected": ratio(
                    len(route_completed),
                    len(route_decisions),
                ),

                "on_time_rate_of_selected": ratio(
                    len(route_on_time),
                    len(route_decisions),
                ),

                "total_latency_ms": field_stats(
                    route_completed,
                    "total_latency_ms",
                ),

                "dispatch_to_response_ms": field_stats(
                    route_completed,
                    "dispatch_to_response_ms",
                ),

                "decision_overhead_ms": interval_stats(
                    route_decisions,
                    "decision_start_mono",
                    "td_mono",
                ),
            }

        summary["route_statistics"] = route_statistics

        # --------------------------------------------------
        # Network statistics
        # --------------------------------------------------

        workload_network_bytes = int(
            m2_summary["successful_network_bytes"]
        )

        completed_inference_bytes = sum(
            int(row.get("transmitted_bytes") or 0)
            for row in cloud_rows
        )

        summary["network_statistics"] = {

            "rtt_definition":
                "edge_round_trip_minus_cloud_residence",

            "byte_scope":
                "application_frames_including_length_prefix",

            "successful_workload_transfer_bytes":
                workload_network_bytes,

            "completed_inference_transfer_bytes":
                completed_inference_bytes,

            "successful_transfer_bytes_not_in_completed_inference":
                workload_network_bytes
                - completed_inference_bytes,

            "mean_workload_transfer_bytes_per_offered":
                ratio(workload_network_bytes, offered),

            "successful_cloud_transactions":
                len(cloud_transactions),

            "valid_workload_rtt_samples":
                len(valid_network_rows),

            "invalid_workload_timing_samples": sum(
                row.get("network_timing_valid") is not True
                for row in cloud_transactions
            ),

            "m2_failed_network_transfers": int(
                m2_summary["failed_network_transfers"]
            ),

            "m2_network_samples_including_active": int(
                m2_summary["network_samples"]
            ),

            "m2_invalid_samples_including_active": int(
                m2_summary["invalid_network_samples"]
            ),

            "cloud_remote_state_unknown_records": sum(
                row.get("cloud_remote_state_unknown") is True
                for row in rows
            ),

            "cloud_outstanding_at_end": int(
                m2_summary["cloud_outstanding"]
            ),

            "rtt_ms_final": finite_nonnegative(
                m2_summary.get("rtt_ms")
            ),

            "rtt_source_final":
                m2_summary.get("rtt_source"),

            "tau_hat_bps_final": finite_nonnegative(
                m2_summary.get("tau_hat_bps")
            ),

            "workload_rtt_ms":
                latency["cloud_network_rtt_ms"],

            "workload_cloud_residence_ms":
                latency["cloud_residence_ms"],
        }

        # Legacy byte fields retain their original scope.
        # Use network_statistics for explicit byte accounting.

        summary["application_bytes_transferred_scope"] = (
            "legacy_record_transmitted_bytes"
        )

        return summary


    def _write_outputs(self, rows: list[dict[str, Any]], summary: dict[str, Any]) -> None:
        # CSV contains scalar columns; nested state and decision fields are JSON strings.
        csv_path = self.output_dir / "m5_requests.csv"
        columns = sorted({key for row in rows for key in row.keys()})
        with csv_path.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({
                    key: json.dumps(value, ensure_ascii=False, allow_nan=False, default=str)
                    if isinstance(value, (dict, list, tuple)) else value
                    for key, value in row.items()
                })

        jsonl_path = self.output_dir / "m5_requests.jsonl"
        with jsonl_path.open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False, default=str) + "\n")

        with (self.output_dir / "m5_summary.json").open("w", encoding="utf-8") as stream:
            json.dump(summary, stream, ensure_ascii=False, indent=2, allow_nan=False, default=str)

        with (self.output_dir / "m5_report.txt").open("w", encoding="utf-8") as stream:
            stream.write("PRO-IDS M5 RUN REPORT\n")
            stream.write("=" * 72 + "\n")
            stream.write(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False, default=str))
            stream.write("\n")

    def run(self, *, max_requests: int | None = None, pace: bool | None = None) -> M5RunResult:
        self.run_start_mono = time.perf_counter()
        self.m2.start()
        try:
            self.warmup()
        except BaseException:
            self.m2.stop()
            raise
        self.network_monitor.start()

        workers: list[threading.Thread] = []
        watchdog = threading.Thread(
            target=self._deadline_watchdog,
            name="M5-Deadline-Watchdog",
            daemon=True,
        )
        watchdog.start()
        for index in range(self.edge_workers):
            thread = threading.Thread(target=self._edge_worker, name=f"M5-Edge-{index}", daemon=True)
            thread.start(); workers.append(thread)
        for index in range(self.uplink_workers):
            thread = threading.Thread(target=self._uplink_worker, name=f"M5-Uplink-{index}", daemon=True)
            thread.start(); workers.append(thread)
        producer = threading.Thread(
            target=self._producer,
            kwargs={"max_requests": max_requests, "pace": pace},
            name="M5-M1-Producer",
            daemon=True,
        )
        dispatcher = threading.Thread(target=self._dispatcher, name="M5-M4-Dispatcher", daemon=True)
        # Measure workload separately from startup.
        workload_start_mono = time.perf_counter()

        producer.start(); dispatcher.start()

        # Startup is complete. In live stdin mode, the
        # external traffic generator may now begin replay.
        print("[M5] READY", flush=True)

        producer.join()
        dispatcher.join()
        self.ingress.join()

        # Ensure Cloud uplinks have been delivered before waiting on Cloud queue.
        self.edge_queue.join()
        self.uplink_queue.join()

        workload_end_mono = time.perf_counter()

        # Stop deadline observation only after all work has reached a terminal
        # state. Cloud n_c is released by the worker after response delivery.
        self.watchdog_stop.set()
        watchdog.join(timeout=2.0)

        # Stop all worker pools.
        for _ in range(self.edge_workers): self.edge_queue.put(self.stop_workers)
        for _ in range(self.uplink_workers): self.uplink_queue.put(self.stop_workers)
        for thread in workers: thread.join(timeout=5.0)

        self.network_monitor.stop()
        self.client.close()
        self.m2.sample_once()
        self.m2.stop()
        m2_summary = self.m2.summary()

        with self.records_lock:
            rows = list(self.records_by_id.values())
        rows.sort(key=lambda row: float(row.get("t0_mono", 0.0)))
        m1_summary = self.m1.summary()
        summary = self._build_summary(rows, m1_summary, m2_summary)
        summary["wall_clock_runtime_s"] = time.perf_counter() - self.run_start_mono

        workload_runtime_s = max(
            0.0,
            workload_end_mono - workload_start_mono,
        )

        startup_runtime_s = max(
            0.0,
            workload_start_mono - self.run_start_mono,
        )

        post_workload_runtime_s = max(
            0.0,
            summary["wall_clock_runtime_s"]
            - startup_runtime_s
            - workload_runtime_s,
        )

        summary["runtime_statistics"] = {
            "startup_runtime_s": startup_runtime_s,

            "workload_runtime_s": workload_runtime_s,

            "post_workload_runtime_s":
                post_workload_runtime_s,

            "wall_clock_runtime_s":
                summary["wall_clock_runtime_s"],

            "workload_scope":
                "producer_start_to_all_execution_queues_drained",
        }

        accounting = summary["request_accounting"]
        outcomes = summary["execution_outcomes"]

        throughput_valid = (
            summary["metrics_valid"]
            and workload_runtime_s > 0.0
        )

        def workload_rate(count):
            return (
                count / workload_runtime_s
                if throughput_valid
                else None
            )

        summary["throughput_statistics"] = {
            "unit": "requests_per_second",

            "valid": throughput_valid,

            "offered_rps": workload_rate(
                accounting["offered"]
            ),

            "admitted_rps": workload_rate(
                accounting["admitted"]
            ),

            "completed_rps": workload_rate(
                outcomes["completed"]
            ),

            "on_time_rps": workload_rate(
                outcomes["on_time"]
            ),
        }
        summary["output_dir"] = str(self.output_dir)
        self._write_outputs(rows, summary)
        return M5RunResult(self.run_id, self.output_dir, summary, rows)

