"""
M2/monitor.py

PRO-IDS M2 - SYSTEM MONITOR.

Network measurement contract
============================

Edge measures:

    edge_round_trip_ms

From immediately before sending the complete request body
until the complete response body has been received.

Cloud measures:

    cloud_residence_ms

From receiving the complete request body until the response
is ready to be sent.

It includes:

    - Cloud queue waiting
    - Detector inference
    - Response preparation

M2 derives:

    network_rtt_ms =
        edge_round_trip_ms - cloud_residence_ms

The two durations are measured by separate monotonic clocks.
No absolute timestamps are subtracted between machines.

Effective goodput:

    tau_sample_bps =
        8 * (request_bytes + response_bytes)
        / (network_rtt_ms / 1000)

Cloud residence is not part of rtt_ms.
It must not be added again to M3 latency predictions.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time

from collections import deque
from pathlib import Path
from typing import Any

try:
    import psutil

except ImportError as exc:

    raise ImportError(
        "M2 requires psutil. Install it using: pip install psutil"
    ) from exc


from .metrics import (
    CounterRate,
    EMA,
    GoodputRate,
    worker_utilization,
)

from .state import SystemState


class SystemMonitor:
    """
    M2 System Monitor.

    Responsibilities:
        1. Monitor Edge and Cloud queues.
        2. Estimate request arrival rate.
        3. Estimate detector service rates.
        4. Monitor CPU utilization.
        5. Measure network-only Edge-Cloud RTT.
        6. Estimate effective application goodput.
        7. Track Cloud outstanding requests.
        8. Track Cloud telemetry freshness.
        9. Publish state to M3 and M4.
        10. Save monitoring history and JSONL logs.

    M2 does not:
        - Execute detectors.
        - Select Edge or Cloud.
        - Perform offloading.
        - Train ML models.
    """

    # ======================================================
    # INITIALIZATION
    # ======================================================

    def __init__(
        self,
        config: dict[str, Any] | None = None
    ) -> None:

        supplied = config or {}

        # Accept either config["m2"] or the whole config.yaml.
        if isinstance(supplied.get("m2"), dict):

            supplied = supplied["m2"]

        if not isinstance(supplied, dict):

            raise TypeError(
                "M2 configuration must be a dictionary"
            )

        self.config = supplied

        self.lock = threading.RLock()

        self.stop_event = threading.Event()

        self.enabled = bool(
            self.config.get("enabled", True)
        )

        # --------------------------------------------------
        # 1. SAMPLING AND EMA
        # --------------------------------------------------

        self.interval_s = self._positive_float(
            self.config.get(
                "sampling_interval_ms",
                500.0
            ),
            "sampling_interval_ms"
        ) / 1000.0

        ema_cfg = self.config.get(
            "ema",
            {}
        ) or {}

        self.ema_enabled = bool(
            ema_cfg.get("enabled", True)
        )

        self.alpha = float(
            ema_cfg.get("alpha", 0.3)
        )

        if (
            not math.isfinite(self.alpha)
            or not 0.0 < self.alpha <= 1.0
        ):

            raise ValueError(
                "m2.ema.alpha must be in (0, 1]"
            )

        # --------------------------------------------------
        # 2. EDGE / CLOUD CONFIGURATION
        # --------------------------------------------------

        edge_cfg = self.config.get(
            "edge",
            {}
        ) or {}

        cloud_cfg = self.config.get(
            "cloud",
            {}
        ) or {}

        network_cfg = self.config.get(
            "network",
            {}
        ) or {}

        utilization_cfg = self.config.get(
            "utilization",
            {}
        ) or {}

        state_cfg = self.config.get(
            "state",
            {}
        ) or {}

        logging_cfg = self.config.get(
            "logging",
            {}
        ) or {}

        self.edge_enabled = bool(
            edge_cfg.get("enabled", True)
        )

        self.cloud_enabled = bool(
            cloud_cfg.get("enabled", True)
        )

        self.edge_workers = self._positive_int(
            edge_cfg.get("workers", 4),
            "edge.workers"
        )

        self.cloud_workers = self._positive_int(
            cloud_cfg.get("workers", 12),
            "cloud.workers"
        )

        self.edge_queue_capacity = self._nonnegative_int(
            edge_cfg.get("queue_capacity", 200),
            "edge.queue_capacity"
        )

        self.cloud_queue_capacity = self._nonnegative_int(
            cloud_cfg.get("queue_capacity", 600),
            "cloud.queue_capacity"
        )

        # K_c: maximum Cloud requests dispatched but not terminal.
        self.cloud_max_outstanding = self._positive_int(
            cloud_cfg.get(
                "max_outstanding",
                self.cloud_workers + self.cloud_queue_capacity
            ),
            "cloud.max_outstanding"
        )

        if self.cloud_max_outstanding < self.cloud_workers:

            raise ValueError(
                "m2.cloud.max_outstanding must be >= cloud.workers"
            )

        # Cloud queue measurement:
        #
        # events:
        #     q_c is calculated from enqueue/start events.
        #
        # outstanding_proxy:
        #     q_c is approximated by n_c.
        #     This must be explicitly marked as a proxy.

        self.cloud_queue_mode = str(
            cloud_cfg.get(
                "queue_mode",
                "events"
            )
        ).strip().lower()

        if self.cloud_queue_mode not in {
            "events",
            "outstanding_proxy"
        }:

            raise ValueError(
                "m2.cloud.queue_mode must be "
                "'events' or 'outstanding_proxy'"
            )

        # --------------------------------------------------
        # 3. CPU UTILIZATION
        # --------------------------------------------------

        self.utilization_source = str(
            utilization_cfg.get(
                "source",
                "system_cpu"
            )
        ).lower()

        if self.utilization_source not in {
            "system_cpu",
            "worker"
        }:

            raise ValueError(
                "m2.utilization.source must be "
                "'system_cpu' or 'worker'"
            )

        self.cpu_override: dict[str, float | None] = {

            "edge": None,

            "cloud": None,
        }

        # Prime psutil.
        psutil.cpu_percent(interval=None)

        # --------------------------------------------------
        # 4. NETWORK ESTIMATION
        # --------------------------------------------------

        # Config value is only an initial seed.
        # It must not be reported as a measured RTT.

        self.initial_rtt_ms = self._nonnegative_float(
            network_cfg.get(
                "initial_rtt_ms",
                0.0
            ),
            "network.initial_rtt_ms"
        )

        self.rtt_ema = EMA(
            self.alpha,
            self.ema_enabled
        )

        self.rtt_value = self.initial_rtt_ms

        self.rtt_source = (
            "config_seed"
            if self.initial_rtt_ms > 0.0
            else "unmeasured"
        )

        self.goodput_rate = GoodputRate(
            alpha=self.alpha,
            ema_enabled=self.ema_enabled
        )

        self.successful_network_bytes = 0

        self.failed_network_transfers = 0

        self.network_samples = 0

        self.invalid_network_samples = 0

        self.last_network_sample: dict[str, Any] | None = None

        # --------------------------------------------------
        # 5. REQUEST COUNTERS
        # --------------------------------------------------

        self.total_arrivals = 0

        self.total_completed = {
            "edge": 0,
            "cloud": 0
        }

        self.total_dropped = 0

        self.dropped_by_node = {
            "edge": 0,
            "cloud": 0
        }

        # --------------------------------------------------
        # 6. EXACT QUEUE TRACKING
        # --------------------------------------------------

        self.waiting = {
            "edge": 0,
            "cloud": 0
        }

        self.active = {
            "edge": 0,
            "cloud": 0
        }

        self.queued_ids = {
            "edge": set(),
            "cloud": set()
        }

        self.active_ids = {
            "edge": set(),
            "cloud": set()
        }

        # --------------------------------------------------
        # 7. CLOUD OUTSTANDING REQUESTS
        # --------------------------------------------------

        # n_c includes:
        #
        #   - Upload in progress
        #   - Waiting at Cloud
        #   - Cloud inference
        #   - Response in transit
        #
        # It is decremented only when Cloud is terminal.

        self.cloud_outstanding_ids: set[str] = set()

        self.cloud_outstanding_anonymous = 0

        # --------------------------------------------------
        # 8. SERVICE AND TELEMETRY HEALTH
        # --------------------------------------------------

        self.edge_service_ok = self.edge_enabled

        self.cloud_service_ok = self.cloud_enabled

        self.cloud_telemetry_ok = self.cloud_enabled

        self.last_cloud_telemetry_mono = None

        # Local simulation can directly observe both nodes.
        # Distributed deployment uses explicit telemetry events.
        self._cloud_telemetry_is_local = not bool(cloud_cfg.get("remote_telemetry", False))
        self.remote_sequence = -1
        self.remote_epoch = None
        self.probe_bytes = 0
        if not self._cloud_telemetry_is_local:
            self.cloud_telemetry_ok = self.cloud_service_ok = False
            self.cpu_override["cloud"] = 0.0

        self.max_cloud_telemetry_age_ms = (
            self._nonnegative_float(
                state_cfg.get(
                    "max_cloud_telemetry_age_ms",
                    1500.0
                ),
                "state.max_cloud_telemetry_age_ms"
            )
        )

        self.unknown_cloud_age_ms = (
            self._nonnegative_float(
                state_cfg.get(
                    "unknown_cloud_age_ms",
                    2000.0
                ),
                "state.unknown_cloud_age_ms"
            )
        )

        # --------------------------------------------------
        # 9. RATE ESTIMATORS
        # --------------------------------------------------

        estimator_start = time.perf_counter()

        self.arrival_rate = CounterRate(
            alpha=self.alpha,
            ema_enabled=self.ema_enabled,
            initial_count=0,
            start_time=estimator_start
        )

        self.edge_service_rate = CounterRate(
            alpha=self.alpha,
            ema_enabled=self.ema_enabled,
            initial_count=0,
            start_time=estimator_start
        )

        self.cloud_service_rate = CounterRate(
            alpha=self.alpha,
            ema_enabled=self.ema_enabled,
            initial_count=0,
            start_time=estimator_start
        )

        # --------------------------------------------------
        # 10. HISTORY
        # --------------------------------------------------

        self.max_history = self._positive_int(
            state_cfg.get(
                "max_history",
                100
            ),
            "state.max_history"
        )

        self.history = deque(
            maxlen=self.max_history
        )

        # --------------------------------------------------
        # 11. LOGGING
        # --------------------------------------------------

        self.log_enabled = bool(
            logging_cfg.get(
                "enabled",
                True
            )
        )

        output_dir = Path(
            logging_cfg.get(
                "output_dir",
                "results/M2"
            )
        ).expanduser()

        if not output_dir.is_absolute():

            output_dir = (
                Path.cwd() / output_dir
            ).resolve()

        self.output_dir = output_dir

        if self.log_enabled:

            self.output_dir.mkdir(
                parents=True,
                exist_ok=True
            )

        self.log_path = (
            self.output_dir
            / str(
                logging_cfg.get(
                    "filename",
                    "m2_monitoring.jsonl"
                )
            )
        )

        # --------------------------------------------------
        # 12. THREADING
        # --------------------------------------------------

        self.running = False

        self.thread: threading.Thread | None = None

        self.last_snapshot: dict[str, Any] | None = None

        # --------------------------------------------------
        # 13. INITIAL STATE
        # --------------------------------------------------

        self.state = SystemState(

            rtt_ms=self.rtt_value,

            rtt_source=self.rtt_source,

            edge_enabled=self.edge_enabled,

            cloud_enabled=self.cloud_enabled,

            edge_service_ok=self.edge_service_ok,

            cloud_service_ok=self.cloud_service_ok,

            cloud_telemetry_ok=self.cloud_telemetry_ok
        )

    # ======================================================
    # VALIDATION HELPERS
    # ======================================================

    @staticmethod
    def _positive_int(
        value: Any,
        name: str
    ) -> int:

        result = int(value)

        if result <= 0:
            raise ValueError(
                f"m2.{name} must be > 0"
            )

        return result

    @staticmethod
    def _nonnegative_int(
        value: Any,
        name: str
    ) -> int:

        result = int(value)

        if result < 0:
            raise ValueError(
                f"m2.{name} must be >= 0"
            )

        return result

    @staticmethod
    def _positive_float(
        value: Any,
        name: str
    ) -> float:

        result = float(value)

        if (
            not math.isfinite(result)
            or result <= 0.0
        ):

            raise ValueError(
                f"m2.{name} must be finite and > 0"
            )

        return result

    @staticmethod
    def _nonnegative_float(
        value: Any,
        name: str
    ) -> float:

        result = float(value)

        if (
            not math.isfinite(result)
            or result < 0.0
        ):

            raise ValueError(
                f"m2.{name} must be finite and >= 0"
            )

        return result

    @staticmethod
    def _validate_node(node: str) -> str:

        result = str(node).lower()

        if result not in {"edge", "cloud"}:
            raise ValueError(
                "node must be 'edge' or 'cloud'"
            )

        return result

    @staticmethod
    def _request_id(
        request_id: Any
    ) -> str | None:

        if request_id is None:
            return None

        result = str(request_id).strip()

        return result or None

    # ======================================================
    # EVENTS FROM M1
    # ======================================================

    def on_arrival(
        self,
        request_id: str | None = None
    ) -> None:
        """
        Call once when M1 has prepared the feature vector.

        This is t0, the beginning of the processing deadline.
        """

        with self.lock:

            self.total_arrivals += 1

    # ======================================================
    # QUEUE EVENTS FROM M5
    # ======================================================

    def on_enqueue(
        self,
        node: str,
        request_id: str | None = None
    ) -> bool:
        """
        Reserve one waiting-queue entry before the actual queue insertion.

        Call immediately before the real queue's put operation.

        If insertion fails, call:

            on_drop(node, request_id, was_queued=True)

        This ordering prevents a fast worker from consuming an item
        before M2 receives its enqueue event.
        """

        node = self._validate_node(node)

        request_id = self._request_id(
            request_id
        )

        with self.lock:

            enabled = (
                self.edge_enabled
                if node == "edge"
                else self.cloud_enabled
            )

            if not enabled:
                return False

            if request_id is not None:

                if (
                    request_id in self.queued_ids[node]
                    or request_id in self.active_ids[node]
                ):
                    return False

                self.queued_ids[node].add(
                    request_id
                )

            self.waiting[node] += 1

            if node == "cloud":

                # If on_cloud_dispatch() has already been called,
                # this function will not double-count n_c.
                self._cloud_dispatch_locked(
                    request_id
                )

            return True

    def on_start(
        self,
        node: str,
        request_id: str | None = None
    ) -> bool:
        """Record a worker taking a request from its waiting queue."""

        node = self._validate_node(node)

        request_id = self._request_id(
            request_id
        )

        with self.lock:

            if request_id is not None:

                if request_id in self.active_ids[node]:
                    return False

                if request_id in self.queued_ids[node]:

                    self.queued_ids[node].remove(
                        request_id
                    )

                    self.waiting[node] = max(
                        0,
                        self.waiting[node] - 1
                    )

            elif self.waiting[node] > 0:

                self.waiting[node] -= 1

            workers = (
                self.edge_workers
                if node == "edge"
                else self.cloud_workers
            )

            if self.active[node] >= workers:

                raise RuntimeError(
                    f"{node} active workers exceed configured capacity"
                )

            if request_id is not None:

                self.active_ids[node].add(
                    request_id
                )

            self.active[node] += 1

            return True

    # ======================================================
    # CLOUD DISPATCH / OUTSTANDING REQUESTS
    # ======================================================

    def on_cloud_dispatch(
        self,
        request_id: str | None
    ) -> bool:
        """
        Call when Edge starts dispatching a request to Cloud.

        This should happen BEFORE network upload.

        n_c includes upload, waiting, inference and response transit.
        """

        request_id = self._request_id(
            request_id
        )

        with self.lock:

            return self._cloud_dispatch_locked(
                request_id
            )

    def _cloud_dispatch_locked(
        self,
        request_id: str | None
    ) -> bool:

        if request_id is None:

            self.cloud_outstanding_anonymous += 1

            return True

        if request_id in self.cloud_outstanding_ids:
            return False

        self.cloud_outstanding_ids.add(
            request_id
        )

        return True

    def on_cloud_terminal(
        self,
        request_id: str | None
    ) -> bool:
        """
        Mark a Cloud request as terminal.

        Terminal means:
            - Response has returned to Edge, OR
            - Cloud cancellation is confirmed.

        Edge-side timeout alone is NOT terminal.
        """

        request_id = self._request_id(
            request_id
        )

        with self.lock:

            return self._cloud_terminal_locked(
                request_id
            )

    def _cloud_terminal_locked(
        self,
        request_id: str | None
    ) -> bool:

        if request_id is None:

            if self.cloud_outstanding_anonymous <= 0:
                return False

            self.cloud_outstanding_anonymous -= 1

            return True

        if request_id not in self.cloud_outstanding_ids:
            return False

        self.cloud_outstanding_ids.remove(
            request_id
        )

        return True

    # ======================================================
    # INFERENCE COMPLETION
    # ======================================================

    def on_inference_complete(
        self,
        node: str,
        service_ms: float,
        request_id: str | None = None
    ) -> bool:
        """
        Record detector completion and release the active worker.

        mu_e_hat / mu_c_hat are based on detector completions.

        For Cloud, this does NOT decrement n_c:
        the response may still be travelling to Edge.
        """

        node = self._validate_node(node)

        request_id = self._request_id(
            request_id
        )

        self._nonnegative_float(
            service_ms,
            "service_ms"
        )

        with self.lock:

            if request_id is not None:

                if request_id not in self.active_ids[node]:
                    return False

                self.active_ids[node].remove(
                    request_id
                )

            if self.active[node] <= 0:
                return False

            self.active[node] -= 1

            self.total_completed[node] += 1

            return True

    def on_complete(
        self,
        node: str,
        service_ms: float,
        request_id: str | None = None
    ) -> bool:
        """
        Convenience callback when completion also means response returned.

        For Cloud, call this only after Edge receives the response.

        If the Cloud worker becomes free before response delivery,
        use:

            on_inference_complete()
            ...
            on_cloud_terminal()
        """

        node = self._validate_node(node)

        ok = self.on_inference_complete(
            node,
            service_ms,
            request_id
        )

        if ok and node == "cloud":

            self.on_cloud_terminal(
                request_id
            )

        return ok

    # ======================================================
    # DROP / REJECT EVENTS
    # ======================================================

    def on_drop(
        self,
        node: str | None = None,
        request_id: str | None = None,
        was_queued: bool = False,
        cloud_terminal: bool = True
    ) -> None:
        """
        Report request rejection/drop.

        was_queued:
            True if M2 previously registered this request in a queue.

        cloud_terminal:
            False for client-side timeout when Cloud may still
            continue processing the request.
        """

        request_id = self._request_id(
            request_id
        )

        with self.lock:

            if node is not None:

                node = self._validate_node(
                    node
                )

                if was_queued:

                    if (
                        request_id is not None
                        and request_id in self.queued_ids[node]
                    ):

                        self.queued_ids[node].remove(
                            request_id
                        )

                        self.waiting[node] = max(
                            0,
                            self.waiting[node] - 1
                        )

                    elif request_id is None:

                        self.waiting[node] = max(
                            0,
                            self.waiting[node] - 1
                        )

                self.dropped_by_node[node] += 1

                if node == "cloud" and cloud_terminal:

                    self._cloud_terminal_locked(
                        request_id
                    )

            self.total_dropped += 1

    # ======================================================
    # NETWORK TRANSFER MEASUREMENT
    # ======================================================

    def on_network_transfer(
        self,
        bytes_sent: int,
        bytes_received: int,
        *,
        edge_round_trip_ms: float | None,
        cloud_residence_ms: float | None,
        success: bool = True,
        request_id: str | None = None,
        source: str = "passive",
        update_goodput: bool = True
    ) -> bool:
        """
        Record one completed Cloud transaction.

        Edge measurement:
            edge_round_trip_ms

        Cloud measurement:
            cloud_residence_ms

        Derived network RTT:

            rtt_ms = edge_round_trip_ms - cloud_residence_ms

        Bytes:
            bytes_sent     = actual request body bytes
            bytes_received = actual response body bytes

        These are application-level bytes, excluding
        HTTP/TCP/IP/TLS headers.

        Important:
            A successful transfer with invalid timing still contributes
            to successful_network_bytes, but does not update RTT/goodput.

            A failed or partial transfer contributes neither bytes
            nor RTT/goodput.
        """

        sent = self._nonnegative_int(
            bytes_sent,
            "bytes_sent"
        )

        received = self._nonnegative_int(
            bytes_received,
            "bytes_received"
        )

        total_bytes = sent + received

        # --------------------------------------------------
        # Failed transfer
        # --------------------------------------------------

        if not success:

            with self.lock:

                self.failed_network_transfers += 1

            return False

        with self.lock:

            if source == "active":
                self.probe_bytes += total_bytes
            else:
                self.successful_network_bytes += total_bytes

            # --------------------------------------------------
            # Missing measurement
            # --------------------------------------------------

            if (
                edge_round_trip_ms is None
                or cloud_residence_ms is None
            ):

                self.invalid_network_samples += 1

                return False

            # --------------------------------------------------
            # Validate durations
            # --------------------------------------------------

            try:

                edge_total = self._positive_float(
                    edge_round_trip_ms,
                    "edge_round_trip_ms"
                )

                cloud_residence = self._nonnegative_float(
                    cloud_residence_ms,
                    "cloud_residence_ms"
                )

            except (TypeError, ValueError):

                self.invalid_network_samples += 1

                return False

            # --------------------------------------------------
            # Network-only RTT
            # --------------------------------------------------

            network_rtt = (
                edge_total - cloud_residence
            )

            if (
                not math.isfinite(network_rtt)
                or network_rtt <= 0.0
            ):

                self.invalid_network_samples += 1

                return False

            if total_bytes <= 0:

                self.invalid_network_samples += 1

                return False

            # --------------------------------------------------
            # Update RTT EMA
            # --------------------------------------------------

            updated_rtt = self.rtt_ema.update(
                network_rtt
            )

            self.rtt_value = float(
                network_rtt
                if updated_rtt is None
                else updated_rtt
            )

            self.rtt_source = (
                "measured_ema"
                if self.ema_enabled
                else "measured"
            )

            # --------------------------------------------------
            # Effective goodput
            # --------------------------------------------------

            tau = self.goodput_rate.update_transfer(
                transferred_bytes=total_bytes,
                network_rtt_ms=network_rtt
            ) if update_goodput else self.goodput_rate.get(0.0)

            self.network_samples += 1

            # --------------------------------------------------
            # Save latest transaction
            # --------------------------------------------------

            self.last_network_sample = {

                "source": source,
                "request_id": (
                    str(request_id)
                    if request_id is not None
                    else ""
                ),

                "bytes_sent": sent,

                "bytes_received": received,

                "edge_round_trip_ms": edge_total,

                "cloud_residence_ms": cloud_residence,

                "rtt_ms": network_rtt,

                "goodput_sample_bps": (
                    total_bytes * 8.0
                    / (network_rtt / 1000.0)
                ),

                "tau_hat_bps": tau,
            }

            return True

    # ======================================================
    # CPU TELEMETRY
    # ======================================================

    def update_cpu_utilization(
        self,
        node: str,
        cpu_percent: float
    ) -> None:
        """Accept CPU telemetry for a specific Edge/Cloud node."""

        node = self._validate_node(
            node
        )

        value = float(cpu_percent)

        if (
            not math.isfinite(value)
            or not 0.0 <= value <= 100.0
        ):

            raise ValueError(
                "cpu_percent must be finite and in [0, 100]"
            )

        with self.lock:

            self.cpu_override[node] = value

    # ======================================================
    # SERVICE HEALTH
    # ======================================================

    def set_edge_service_status(
        self,
        healthy: bool
    ) -> None:

        with self.lock:

            self.edge_service_ok = (
                bool(healthy)
                and self.edge_enabled
            )

    def set_cloud_service_status(
        self,
        healthy: bool
    ) -> None:

        with self.lock:

            self.cloud_service_ok = (
                bool(healthy)
                and self.cloud_enabled
            )

    # ======================================================
    # CLOUD TELEMETRY
    # ======================================================

    def set_cloud_telemetry_status(
        self,
        healthy: bool
    ) -> None:
        """
        Update Cloud telemetry connection status.

        When telemetry is lost, h_c_ms continues to grow.
        """

        now = time.perf_counter()

        with self.lock:

            self.cloud_telemetry_ok = (
                bool(healthy)
                and self.cloud_enabled
            )

            self._cloud_telemetry_is_local = False

            if self.cloud_telemetry_ok:

                self.last_cloud_telemetry_mono = now

    def update_cloud_telemetry(self, telemetry):
        """Apply ordered snapshots, never replay remote queue events."""
        q, busy, count = (int(telemetry[k]) for k in ("q_c", "busy_workers", "completed"))
        cpu = float(telemetry["u_c"])
        seq, epoch = int(telemetry["sequence"]), str(telemetry["epoch"])
        if not (0 <= q <= self.cloud_queue_capacity and 0 <= busy <= self.cloud_workers and count >= 0 and 0 <= cpu <= 100):
            raise ValueError("invalid remote telemetry")
        with self.lock:
            if self.remote_epoch is not None and epoch != self.remote_epoch:
                self.cloud_service_ok = self.cloud_telemetry_ok = False
                raise RuntimeError("Cloud restarted; restart Edge run for reconciliation")
            if seq <= self.remote_sequence:
                return False
            if self.remote_epoch is None:
                self.cloud_service_rate.previous_count = count
                self.cloud_service_rate.previous_time = time.perf_counter()
            self.remote_epoch, self.remote_sequence = epoch, seq
            self.waiting["cloud"], self.active["cloud"] = q, busy
            self.total_completed["cloud"] = count
            self.cpu_override["cloud"] = cpu
            self.cloud_service_ok = self.cloud_enabled
            self.mark_cloud_telemetry_received()
            return True

    def mark_cloud_telemetry_received(self) -> None:
        """
        Call after receiving a fresh Cloud telemetry snapshot.

        The timestamp is recorded using the Edge monotonic clock.
        """

        now = time.perf_counter()

        with self.lock:

            self.cloud_telemetry_ok = self.cloud_enabled

            self._cloud_telemetry_is_local = False

            self.last_cloud_telemetry_mono = now

    # ======================================================
    # STATE SAMPLING
    # ======================================================

    def _cloud_age_ms_locked(
        self,
        now_mono: float
    ) -> float:

        if self.last_cloud_telemetry_mono is None:

            return float(
                self.unknown_cloud_age_ms
            )

        return max(
            0.0,
            (
                now_mono
                - self.last_cloud_telemetry_mono
            ) * 1000.0
        )

    def _sample_once_locked(
        self,
        now_mono: float,
        system_cpu: float
    ) -> dict[str, Any]:
        """Build a SystemState. Caller must hold self.lock."""

        # --------------------------------------------------
        # CPU UTILIZATION
        # --------------------------------------------------

        if self.utilization_source == "worker":

            u_e = (
                worker_utilization(
                    self.active["edge"],
                    self.edge_workers
                ) * 100.0
            )

            u_c = (
                worker_utilization(
                    self.active["cloud"],
                    self.cloud_workers
                ) * 100.0
            )

        else:

            u_e = (
                system_cpu
                if self.cpu_override["edge"] is None
                else self.cpu_override["edge"]
            )

            u_c = (
                system_cpu
                if self.cpu_override["cloud"] is None
                else self.cpu_override["cloud"]
            )

        # --------------------------------------------------
        # ARRIVAL RATE
        # --------------------------------------------------

        lambda_hat = self.arrival_rate.update(
            self.total_arrivals,
            now_mono
        )

        # --------------------------------------------------
        # SERVICE RATES
        # --------------------------------------------------

        mu_e_hat = self.edge_service_rate.update(
            self.total_completed["edge"],
            now_mono
        )

        mu_c_hat = self.cloud_service_rate.update(
            self.total_completed["cloud"],
            now_mono
        )

        # --------------------------------------------------
        # CLOUD TELEMETRY FRESHNESS
        # --------------------------------------------------

        # Local simulation directly observes both nodes.
        # Each sample is treated as a fresh local observation.

        if (
            self.cloud_telemetry_ok
            and self._cloud_telemetry_is_local
        ):

            self.last_cloud_telemetry_mono = now_mono

        h_c_ms = self._cloud_age_ms_locked(
            now_mono
        )

        # --------------------------------------------------
        # CLOUD OUTSTANDING REQUESTS
        # --------------------------------------------------

        n_c = (
            len(self.cloud_outstanding_ids)
            + self.cloud_outstanding_anonymous
        )

        # --------------------------------------------------
        # QUEUE VALUES
        # --------------------------------------------------

        q_e = self.waiting["edge"]

        if self.cloud_queue_mode == "outstanding_proxy":

            q_c = n_c

            q_c_is_proxy = True

        else:

            q_c = self.waiting["cloud"]

            q_c_is_proxy = False

        # --------------------------------------------------
        # BUILD SYSTEM STATE
        # --------------------------------------------------

        self.state = SystemState(

            timestamp=time.time(),

            timestamp_mono=now_mono,

            q_e=int(
                self.waiting["edge"]
            ),

            q_c=int(q_c),

            active_e=int(
                self.active["edge"]
            ),

            active_c=int(
                self.active["cloud"]
            ),

            in_flight_e=int(
                self.waiting["edge"]
                + self.active["edge"]
            ),

            in_flight_c=int(
                self.waiting["cloud"]
                + self.active["cloud"]
            ),

            u_e=float(u_e),

            u_c=float(u_c),

            worker_utilization_e=float(
                worker_utilization(
                    self.active["edge"],
                    self.edge_workers
                )
            ),

            worker_utilization_c=float(
                worker_utilization(
                    self.active["cloud"],
                    self.cloud_workers
                )
            ),

            lambda_hat=float(lambda_hat),

            mu_e_hat=float(mu_e_hat),

            mu_c_hat=float(mu_c_hat),

            rtt_ms=float(
                self.rtt_value
            ),

            rtt_source=self.rtt_source,

            tau_hat_bps=float(
                self.goodput_rate.get(0.0)
            ),

            n_c=int(n_c),

            h_c_ms=float(h_c_ms),

            edge_service_ok=bool(
                self.edge_service_ok
            ),

            cloud_service_ok=bool(
                self.cloud_service_ok
            ),

            cloud_telemetry_ok=bool(
                self.cloud_telemetry_ok
            ),

            q_e_is_proxy=False,

            q_c_is_proxy=q_c_is_proxy,

            total_arrivals=int(
                self.total_arrivals
            ),

            total_completed_e=int(
                self.total_completed["edge"]
            ),

            total_completed_c=int(
                self.total_completed["cloud"]
            ),

            total_dropped=int(
                self.total_dropped
            ),

            successful_network_bytes=int(
                self.successful_network_bytes
            ),

            failed_network_transfers=int(
                self.failed_network_transfers
            ),

            network_samples=int(
                self.network_samples
            ),

            invalid_network_samples=int(
                self.invalid_network_samples
            ),

            edge_enabled=self.edge_enabled,

            cloud_enabled=self.cloud_enabled
        )

        snapshot = self.state.to_dict()

        if self.last_network_sample is not None:

            snapshot["last_network_sample"] = dict(
                self.last_network_sample
            )

        self.history.append(
            snapshot
        )

        return snapshot

    def sample_once(self) -> dict[str, Any]:
        """Take and publish one monitoring snapshot."""

        now = time.perf_counter()

        system_cpu = float(
            psutil.cpu_percent(interval=None)
        )

        with self.lock:

            snapshot = self._sample_once_locked(
                now,
                system_cpu
            )

            self.last_snapshot = snapshot

        self._write_log(
            snapshot
        )

        return dict(snapshot)

    # ======================================================
    # READ STATE
    # ======================================================

    def get_state(self) -> dict[str, Any]:
        """
        Return the latest state.

        h_c_ms is recalculated at read time, so M4 receives
        the actual Cloud telemetry age rather than its age
        at the previous sampling tick.
        """

        now = time.perf_counter()

        with self.lock:

            snapshot = (
                self.state.to_dict()
                if self.last_snapshot is None
                else dict(self.last_snapshot)
            )

            snapshot.update(n_c=len(self.cloud_outstanding_ids)+self.cloud_outstanding_anonymous,
                            cloud_service_ok=self.cloud_service_ok,
                            cloud_telemetry_ok=self.cloud_telemetry_ok)
            if not self._cloud_telemetry_is_local:
                snapshot.update(q_c=self.waiting["cloud"], u_c=self.cpu_override["cloud"],
                                rtt_ms=self.rtt_value, rtt_source=self.rtt_source,
                                tau_hat_bps=self.goodput_rate.get(0.0))
            snapshot["h_c_ms"] = (
                self._cloud_age_ms_locked(now)
            )

            return snapshot

    def get_history(self) -> list[dict[str, Any]]:
        """Return a copy of monitoring history."""

        with self.lock:

            return [
                dict(item)
                for item in self.history
            ]

    # ======================================================
    # M3 LATENCY FEATURES
    # ======================================================

    def get_latency_features(
        self,
        node: str = "cloud"
    ) -> dict[str, float]:
        """
        Convert M2 state into M3 latency feature inputs.

        Both models receive the same network RTT.

        n_c is added only for the Cloud predictor.
        """

        node = self._validate_node(
            node
        )

        snapshot = self.get_state()

        result = {

            "q_e": float(snapshot["q_e"]),

            "q_c": float(snapshot["q_c"]),

            "u_e": float(snapshot["u_e"]),

            "u_c": float(snapshot["u_c"]),

            "lambda_hat": float(snapshot["lambda_hat"]),

            "mu_e_hat": float(snapshot["mu_e_hat"]),

            "mu_c_hat": float(snapshot["mu_c_hat"]),

            "rtt_ms": float(snapshot["rtt_ms"]),

            "tau_hat_bps": float(snapshot["tau_hat_bps"]),

            "h_c_ms": float(snapshot["h_c_ms"]),
        }

        if node == "cloud":

            result["n_c"] = float(
                snapshot["n_c"]
            )

        return result

    # ======================================================
    # ROUTE AVAILABILITY FOR M4
    # ======================================================

    def route_status(self) -> dict[str, Any]:
        """
        Return route availability hints.

        M2 does not choose the route.

        Cloud availability considers:
            - Cloud service status
            - Cloud telemetry freshness
            - n_c < K_c
            - Queue capacity
        """

        now = time.perf_counter()

        with self.lock:

            cloud_age = self._cloud_age_ms_locked(
                now
            )

            n_c = (
                len(self.cloud_outstanding_ids)
                + self.cloud_outstanding_anonymous
            )

            q_c = (
                n_c
                if self.cloud_queue_mode == "outstanding_proxy"
                else self.waiting["cloud"]
            )

            edge_queue_has_space = (
                self.waiting["edge"]
                < self.edge_queue_capacity
            )

            # In proxy mode q_c includes upload, active inference
            # and response transit. It must not be compared with
            # waiting-queue capacity. K_c is the applicable limit.

            cloud_queue_has_space = (
                True
                if self.cloud_queue_mode == "outstanding_proxy"
                else (
                    self.waiting["cloud"]
                    < self.cloud_queue_capacity
                )
            )

            edge_worker_available = (
                self.active["edge"]
                < self.edge_workers
            )

            cloud_worker_available = (
                self.active["cloud"]
                < self.cloud_workers
            )

            edge_available = (

                self.edge_enabled

                and self.edge_service_ok

                and (
                    edge_worker_available
                    or edge_queue_has_space
                )
            )

            cloud_available = (

                self.cloud_enabled

                and self.cloud_service_ok

                and self.cloud_telemetry_ok

                and cloud_age <= self.max_cloud_telemetry_age_ms

                and n_c < self.cloud_max_outstanding

                and (
                    cloud_worker_available
                    or cloud_queue_has_space
                )
            )

            return {

                "edge_available": bool(
                    edge_available
                ),

                "cloud_available": bool(
                    cloud_available
                ),

                "q_e": int(
                    self.waiting["edge"]
                ),

                "q_c": int(q_c),

                "q_c_is_proxy": (
                    self.cloud_queue_mode == "outstanding_proxy"
                ),

                "active_e": int(
                    self.active["edge"]
                ),

                "active_c": int(
                    self.active["cloud"]
                ),

                "n_c": int(n_c),

                "cloud_max_outstanding": int(
                    self.cloud_max_outstanding
                ),

                "h_c_ms": float(
                    cloud_age
                ),

                "rtt_ms": float(
                    self.rtt_value
                ),

                "tau_hat_bps": float(
                    self.goodput_rate.get(0.0)
                ),

                "edge_service_ok": bool(
                    self.edge_service_ok
                ),

                "cloud_service_ok": bool(
                    self.cloud_service_ok
                ),

                "cloud_telemetry_ok": bool(
                    self.cloud_telemetry_ok
                ),
            }

    # ======================================================
    # SUMMARY
    # ======================================================

    def summary(self) -> dict[str, Any]:
        """Return aggregate monitoring statistics."""

        with self.lock:

            return {

                "running": self.running,

                "total_arrivals": self.total_arrivals,

                "completed_edge": (
                    self.total_completed["edge"]
                ),

                "completed_cloud": (
                    self.total_completed["cloud"]
                ),

                "dropped": self.total_dropped,

                "waiting_edge": (
                    self.waiting["edge"]
                ),

                "waiting_cloud": (
                    self.waiting["cloud"]
                ),

                "active_edge": (
                    self.active["edge"]
                ),

                "active_cloud": (
                    self.active["cloud"]
                ),

                "cloud_outstanding": (
                    len(self.cloud_outstanding_ids)
                    + self.cloud_outstanding_anonymous
                ),

                "successful_network_bytes": (
                    self.successful_network_bytes
                ),

                "failed_network_transfers": (
                    self.failed_network_transfers
                ),

                "network_samples": (
                    self.network_samples
                ),

                "invalid_network_samples": (
                    self.invalid_network_samples
                ),

                "rtt_ms": self.rtt_value,

                "rtt_source": self.rtt_source,

                "tau_hat_bps": (
                    self.goodput_rate.get(0.0)
                ),

                "last_network_sample": (
                    None
                    if self.last_network_sample is None
                    else dict(self.last_network_sample)
                ),
            }

    # ======================================================
    # LOGGING
    # ======================================================

    def _write_log(
        self,
        snapshot: dict[str, Any]
    ) -> None:

        if not self.log_enabled:
            return

        try:

            with self.log_path.open(
                "a",
                encoding="utf-8"
            ) as stream:

                stream.write(
                    json.dumps(
                        snapshot,
                        ensure_ascii=False,
                        allow_nan=False
                    )
                    + "\n"
                )

        except OSError:

            logging.getLogger("M2").exception(
                "Cannot write M2 JSONL: %s",
                self.log_path
            )

    # ======================================================
    # BACKGROUND SAMPLING
    # ======================================================

    def _sampling_loop(self) -> None:
        """
        Fixed-rate sampling.

        If a sampling cycle overruns, skip missed intervals
        instead of producing catch-up samples.
        """

        next_sample = (
            time.perf_counter()
            + self.interval_s
        )

        while not self.stop_event.is_set():

            delay = (
                next_sample
                - time.perf_counter()
            )

            if (
                delay > 0.0
                and self.stop_event.wait(delay)
            ):

                break

            try:

                self.sample_once()

            except Exception:

                logging.getLogger("M2").exception(
                    "M2 sampling failed"
                )

            next_sample += self.interval_s

            now = time.perf_counter()

            if next_sample <= now:

                next_sample = (
                    now + self.interval_s
                )

    # ======================================================
    # START / STOP
    # ======================================================

    def start(self) -> None:
        """Start M2 monitoring."""

        if not self.enabled:
            return

        with self.lock:

            if self.running:
                return

            self.stop_event.clear()

            self.running = True

        # Take an initial snapshot before workload starts.
        self.sample_once()

        with self.lock:

            self.thread = threading.Thread(
                target=self._sampling_loop,
                name="M2-SystemMonitor",
                daemon=True
            )

            self.thread.start()

    def stop(self) -> None:
        """Stop the sampling thread."""

        with self.lock:

            if not self.running:
                return

            self.running = False

            self.stop_event.set()

            thread = self.thread

        if thread is not None:

            thread.join(
                timeout=max(
                    2.0,
                    self.interval_s * 3.0
                )
            )

    # ======================================================
    # CONTEXT MANAGER
    # ======================================================

    def __enter__(self):

        self.start()

        return self

    def __exit__(
        self,
        exc_type,
        exc_value,
        traceback
    ):

        self.stop()