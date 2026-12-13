"""
M2/metrics.py

PRO-IDS M2 - Metrics and Estimators.

Components:
    - EMA
    - CounterRate
    - GoodputRate
    - worker_utilization
"""

from __future__ import annotations

import math
import time


class EMA:
    """Exponential Moving Average."""

    def __init__(
        self,
        alpha: float = 0.3,
        enabled: bool = True
    ) -> None:

        self.alpha = float(alpha)

        if not math.isfinite(self.alpha) or not 0.0 < self.alpha <= 1.0:
            raise ValueError("EMA alpha must be in (0, 1].")

        self.enabled = bool(enabled)
        self.value: float | None = None

    def update(
        self,
        sample: float | None
    ) -> float | None:

        if sample is None:
            return self.value

        sample = float(sample)

        if not math.isfinite(sample):
            return self.value

        if self.value is None or not self.enabled:
            self.value = sample

        else:
            self.value = (
                self.alpha * sample
                + (1.0 - self.alpha) * self.value
            )

        return self.value

    def get(
        self,
        default: float = 0.0
    ) -> float:

        return float(
            default if self.value is None else self.value
        )

    def reset(self) -> None:
        self.value = None


class CounterRate:
    """
    Estimate event rate from a monotonically increasing counter.

    rate = delta_count / delta_monotonic_time

    Used for:
        lambda_hat
        mu_e_hat
        mu_c_hat

    Counter reset is handled by re-baselining.
    """

    def __init__(
        self,
        alpha: float = 0.3,
        ema_enabled: bool = True,
        initial_count: int = 0,
        start_time: float | None = None
    ) -> None:

        self.ema = EMA(
            alpha,
            ema_enabled
        )

        self.previous_count = int(initial_count)

        self.previous_time = (
            time.perf_counter()
            if start_time is None
            else float(start_time)
        )

    def update(
        self,
        count: int,
        now: float
    ) -> float:

        count = int(count)
        now = float(now)

        dt = now - self.previous_time
        delta = count - self.previous_count

        if dt <= 0.0 or delta < 0:

            self.previous_count = count
            self.previous_time = now

            return self.ema.get(0.0)

        self.previous_count = count
        self.previous_time = now

        value = self.ema.update(
            delta / dt
        )

        return float(
            0.0 if value is None else value
        )


class GoodputRate:
    """
    Estimate effective application-level goodput.

    Each successful Edge-Cloud transaction produces one sample:

        RTT_network_ms =
            edge_round_trip_ms - cloud_residence_ms

        goodput_bps =
            8 * (request_bytes + response_bytes)
            / (RTT_network_ms / 1000)

    The denominator is the actual measured network transfer
    duration, NOT the M2 periodic sampling interval.

    Cloud queue waiting and detector inference are excluded
    before the sample reaches this class.
    """

    def __init__(
        self,
        alpha: float = 0.3,
        ema_enabled: bool = True
    ) -> None:

        self.ema = EMA(
            alpha,
            ema_enabled
        )

        self.samples = 0
        self.last_sample_bps: float | None = None

    def update_transfer(
        self,
        transferred_bytes: int,
        network_rtt_ms: float
    ) -> float:

        transferred_bytes = int(transferred_bytes)
        network_rtt_ms = float(network_rtt_ms)

        if transferred_bytes < 0:
            raise ValueError(
                "transferred_bytes must be >= 0"
            )

        if (
            not math.isfinite(network_rtt_ms)
            or network_rtt_ms <= 0.0
        ):
            raise ValueError(
                "network_rtt_ms must be finite and > 0"
            )

        if transferred_bytes == 0:
            return self.ema.get(0.0)

        sample_bps = (
            transferred_bytes * 8.0
        ) / (network_rtt_ms / 1000.0)

        value = self.ema.update(
            sample_bps
        )

        self.samples += 1
        self.last_sample_bps = sample_bps

        return float(
            0.0 if value is None else value
        )

    def get(
        self,
        default: float = 0.0
    ) -> float:

        return self.ema.get(default)

    def reset(self) -> None:

        self.ema.reset()

        self.samples = 0
        self.last_sample_bps = None


def worker_utilization(
    active_workers: int,
    total_workers: int
) -> float:
    """Logical worker-pool utilization in [0, 1]."""

    if total_workers <= 0:
        return 0.0

    return min(
        1.0,
        max(
            0.0,
            float(active_workers) / float(total_workers)
        )
    )