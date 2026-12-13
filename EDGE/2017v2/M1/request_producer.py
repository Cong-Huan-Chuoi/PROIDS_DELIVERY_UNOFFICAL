
"""
M1/request_producer.py

Independent open-loop request producer.

The producer runs in a dedicated thread.
It does not wait for downstream inference workers.

Ingress overflow policy:
    drop_newest
"""

from __future__ import annotations

import logging
import queue
import threading
import time

from dataclasses import dataclass
from typing import Iterator

from .request import FlowRequest


LOG = logging.getLogger("PRO_IDS.M1.Producer")


@dataclass
class ProducerStats:

    requests_offered: int = 0

    requests_admitted: int = 0

    requests_dropped: int = 0

    producer_errors: int = 0

    total_lateness_ms: float = 0.0

    max_lateness_ms: float = 0.0

    @property
    def mean_lateness_ms(self) -> float:

        if self.requests_offered == 0:
            return 0.0

        return (
            self.total_lateness_ms
            / self.requests_offered
        )


class RequestProducer:
    """
    Runs M1 request generation independently from consumers.

    Example:

        producer = RequestProducer(
            m1=m1,
            ingress_queue=q,
            max_requests=5000
        )

        producer.start()

        # Another thread consumes q.

        producer.join()
    """

    def __init__(
        self,
        m1,
        ingress_queue: queue.Queue,
        max_requests: int | None = None,
        pace: bool | None = None,
        overflow_policy: str = "drop_newest"
    ):

        self.m1 = m1

        self.ingress_queue = ingress_queue

        self.max_requests = max_requests

        self.pace = pace

        self.overflow_policy = str(
            overflow_policy
        ).lower()

        if self.overflow_policy != "drop_newest":
            raise ValueError(
                "Currently only drop_newest is supported"
            )

        if not isinstance(
            ingress_queue,
            queue.Queue
        ):
            raise TypeError(
                "ingress_queue must be queue.Queue"
            )

        self.stats = ProducerStats()

        self.done_event = threading.Event()

        self.stop_event = threading.Event()

        self.thread = None

        self.error = None

    def start(self):
        """Start producer in a dedicated daemon thread."""

        if (
            self.thread is not None
            and self.thread.is_alive()
        ):
            raise RuntimeError(
                "Producer is already running"
            )

        self.done_event.clear()

        self.stop_event.clear()

        self.error = None

        self.thread = threading.Thread(
            target=self.run,
            name="M1-OpenLoop-Producer",
            daemon=True
        )

        self.thread.start()

        return self

    def run(self):
        """
        Producer main loop.

        This method can also be called directly
        for synchronous execution.
        """

        try:

            for request in self.m1.iter_requests(
                max_requests=self.max_requests,
                pace=self.pace
            ):

                if self.stop_event.is_set():
                    break

                self.stats.requests_offered += 1

                lateness = float(
                    request.metadata.get(
                        "producer_lateness_ms",
                        0.0
                    )
                )

                self.stats.total_lateness_ms += lateness

                self.stats.max_lateness_ms = max(
                    self.stats.max_lateness_ms,
                    lateness
                )

                try:

                    self.ingress_queue.put_nowait(
                        request
                    )

                    self.stats.requests_admitted += 1

                except queue.Full:

                    self.stats.requests_dropped += 1

                    LOG.warning(
                        "Ingress queue full: dropped %s",
                        request.request_id
                    )

        except Exception as exc:

            self.error = exc

            self.stats.producer_errors += 1

            LOG.exception(
                "M1 producer failed"
            )

        finally:

            self.done_event.set()

    def stop(self):
        """Request producer shutdown."""

        self.stop_event.set()

    def join(
        self,
        timeout: float | None = None,
        raise_error: bool = True
    ):
        """Wait for producer completion."""

        if self.thread is not None:

            self.thread.join(timeout)

            if self.thread.is_alive():
                return False

        if raise_error and self.error is not None:
            raise RuntimeError(
                "M1 producer failed"
            ) from self.error

        return True

    def is_alive(self) -> bool:

        return (
            self.thread is not None
            and self.thread.is_alive()
        )

    def summary(self) -> dict:

        return {

            "requests_offered": (
                self.stats.requests_offered
            ),

            "requests_admitted": (
                self.stats.requests_admitted
            ),

            "requests_dropped": (
                self.stats.requests_dropped
            ),

            "producer_errors": (
                self.stats.producer_errors
            ),

            "mean_lateness_ms": (
                self.stats.mean_lateness_ms
            ),

            "max_lateness_ms": (
                self.stats.max_lateness_ms
            ),

            "queue_remaining": (
                self.ingress_queue.qsize()
            )
        }
