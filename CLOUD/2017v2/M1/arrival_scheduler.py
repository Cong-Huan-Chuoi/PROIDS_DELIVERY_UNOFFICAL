
"""
M1/arrival_scheduler.py

Open-loop arrival scheduling.

Supported modes:
    - constant
    - poisson
    - unpaced
"""

from __future__ import annotations

import math
import time

import numpy as np


class ArrivalScheduler:

    def __init__(
        self,
        mode: str = "constant",
        rate_per_sec: float | None = 500.0,
        seed: int = 2026
    ):

        self.mode = str(mode).lower()

        self.rate_per_sec = rate_per_sec

        self.rng = np.random.default_rng(seed)

        if self.mode not in {
            "constant",
            "poisson",
            "unpaced"
        }:
            raise ValueError(
                "mode must be constant, poisson or unpaced"
            )

        if self.mode != "unpaced":

            if (
                rate_per_sec is None
                or not math.isfinite(float(rate_per_sec))
                or rate_per_sec <= 0
            ):
                raise ValueError(
                    "rate_per_sec must be finite and > 0"
                )

    def reset(self):
        """Reset random generator for a new run."""

        self.rng = np.random.default_rng(
            self.rng.bit_generator._seed_seq.entropy
        )

    def offset(
        self,
        request_index: int,
        previous_offset: float = 0.0
    ) -> float:
        """
        Return scheduled arrival offset from run start.
        """

        if request_index < 0:
            raise ValueError(
                "request_index must be >= 0"
            )

        if self.mode == "unpaced":
            return 0.0

        rate = float(self.rate_per_sec)

        if self.mode == "constant":

            return request_index / rate

        # Poisson process.
        if request_index == 0:
            return 0.0

        interval = float(
            self.rng.exponential(
                scale=1.0 / rate
            )
        )

        return previous_offset + interval

    @staticmethod
    def wait_until(
        target_mono: float
    ) -> float:
        """
        Wait until an absolute monotonic timestamp.

        Returns the actual current monotonic time.
        """

        while True:

            now = time.perf_counter()

            remaining = target_mono - now

            if remaining <= 0:
                return now

            # Sleep most of the remaining interval.
            # Avoid busy-waiting for the entire interval.
            time.sleep(
                min(remaining, 0.005)
            )

    @staticmethod
    def lateness_ms(
        actual_mono: float,
        target_mono: float
    ) -> float:

        return max(
            0.0,
            (actual_mono - target_mono) * 1000.0
        )
