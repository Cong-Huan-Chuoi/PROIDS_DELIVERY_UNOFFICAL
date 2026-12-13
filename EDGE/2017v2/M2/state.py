"""
M2/state.py

PRO-IDS M2 - System State.

Core state follows Eq. (12):

    s_t = [
        q_e, q_c,
        u_e, u_c,
        lambda_hat,
        mu_e_hat, mu_c_hat,
        rtt_ms,
        tau_hat_bps,
        n_c,
        h_c_ms
    ]
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import time


@dataclass
class SystemState:
    """Current observable Edge-Cloud system state."""

    # ------------------------------------------------------
    # TIME
    # ------------------------------------------------------

    timestamp: float = 0.0

    timestamp_mono: float = 0.0

    # ------------------------------------------------------
    # QUEUE
    # ------------------------------------------------------

    # Waiting requests only.
    q_e: int = 0
    q_c: int = 0

    # Requests currently executing.
    active_e: int = 0
    active_c: int = 0

    # Waiting + active.
    in_flight_e: int = 0
    in_flight_c: int = 0

    # ------------------------------------------------------
    # CPU
    # ------------------------------------------------------

    # CPU utilization in percentage [0, 100].
    u_e: float = 0.0
    u_c: float = 0.0

    # Logical worker utilization [0, 1].
    worker_utilization_e: float = 0.0
    worker_utilization_c: float = 0.0

    # ------------------------------------------------------
    # ARRIVAL AND SERVICE RATES
    # ------------------------------------------------------

    lambda_hat: float = 0.0

    mu_e_hat: float = 0.0
    mu_c_hat: float = 0.0

    # ------------------------------------------------------
    # NETWORK
    # ------------------------------------------------------

    # Network-only Edge-Cloud round-trip time.
    # Excludes Cloud queue and inference time.
    rtt_ms: float = 0.0

    # config_seed / unmeasured / measured / measured_ema
    rtt_source: str = "unmeasured"

    # Effective application-level goodput.
    tau_hat_bps: float = 0.0

    # ------------------------------------------------------
    # CLOUD OUTSTANDING REQUESTS
    # ------------------------------------------------------

    # Requests dispatched to Cloud but not terminal.
    n_c: int = 0

    # ------------------------------------------------------
    # CLOUD TELEMETRY
    # ------------------------------------------------------

    # Cloud telemetry age measured at Edge.
    h_c_ms: float = 0.0

    # ------------------------------------------------------
    # SERVICE STATUS
    # ------------------------------------------------------

    edge_service_ok: bool = True
    cloud_service_ok: bool = True
    cloud_telemetry_ok: bool = True

    # ------------------------------------------------------
    # QUEUE SEMANTICS
    # ------------------------------------------------------

    q_e_is_proxy: bool = False
    q_c_is_proxy: bool = False

    # ------------------------------------------------------
    # DIAGNOSTICS
    # ------------------------------------------------------

    total_arrivals: int = 0

    total_completed_e: int = 0
    total_completed_c: int = 0

    total_dropped: int = 0

    successful_network_bytes: int = 0

    failed_network_transfers: int = 0

    network_samples: int = 0

    invalid_network_samples: int = 0

    edge_enabled: bool = True
    cloud_enabled: bool = True

    # ------------------------------------------------------
    # SERIALIZATION
    # ------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def update_timestamp(self) -> None:

        self.timestamp = time.time()

        self.timestamp_mono = time.perf_counter()

    # ------------------------------------------------------
    # M3 LATENCY FEATURES
    # ------------------------------------------------------

    def latency_features(
        self,
        route: str
    ) -> dict[str, float]:
        """
        Map system state to M3 latency predictor inputs.

        Both routes receive the same network RTT.

        The route-specific predictor handles differences
        in queueing and detector service behavior.

        n_c is included only for Cloud.
        """

        route = str(route).lower()

        if route not in {"edge", "cloud"}:
            raise ValueError(
                "route must be 'edge' or 'cloud'"
            )

        result = {

            "q_e": float(self.q_e),

            "q_c": float(self.q_c),

            "u_e": float(self.u_e),

            "u_c": float(self.u_c),

            "lambda_hat": float(self.lambda_hat),

            "mu_e_hat": float(self.mu_e_hat),

            "mu_c_hat": float(self.mu_c_hat),

            "rtt_ms": float(self.rtt_ms),

            "tau_hat_bps": float(self.tau_hat_bps),

            "h_c_ms": float(self.h_c_ms),
        }

        if route == "cloud":

            result["n_c"] = float(
                self.n_c
            )

        return result