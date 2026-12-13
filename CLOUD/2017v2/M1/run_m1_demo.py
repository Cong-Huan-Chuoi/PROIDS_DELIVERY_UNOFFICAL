
"""
M1/run_m1_demo.py

Standalone M1 open-loop producer test.

Run from project root:

    python -m M1.run_m1_demo

Preview 20 requests:

    python -m M1.run_m1_demo --preview 20

Run all configured requests:

    python -m M1.run_m1_demo --full

Disable pacing:

    python -m M1.run_m1_demo --full --no-pace

Simulate slow consumer:

    python -m M1.run_m1_demo --full --consumer-delay-ms 5
"""

from __future__ import annotations

import argparse
import logging
import queue
import time

from pathlib import Path

import numpy as np

from .module import M1Module
from .request_producer import RequestProducer


def main() -> int:

    parser = argparse.ArgumentParser(
        description="PRO-IDS M1 Open-loop Demo"
    )

    parser.add_argument(
        "--config",
        default="config.yaml"
    )

    parser.add_argument(
        "--preview",
        type=int,
        default=5
    )

    parser.add_argument(
        "--full",
        action="store_true"
    )

    parser.add_argument(
        "--no-pace",
        action="store_true"
    )

    parser.add_argument(
        "--consumer-delay-ms",
        type=float,
        default=0.0
    )

    args = parser.parse_args()

    if args.preview < 0:
        parser.error("--preview must be >= 0")

    if args.consumer_delay_ms < 0:
        parser.error(
            "--consumer-delay-ms must be >= 0"
        )

    logging.basicConfig(
        level=logging.INFO,
        format=(
            "%(asctime)s %(levelname)s "
            "%(name)s: %(message)s"
        )
    )

    # ----------------------------------------------------
    # 1. INITIALIZE M1
    # ----------------------------------------------------

    m1 = M1Module(
        Path(args.config)
    )

    limit = (
        m1.max_requests
        if args.full
        else args.preview
    )

    # ----------------------------------------------------
    # 2. CREATE BOUNDED INGRESS QUEUE
    # ----------------------------------------------------

    ingress_queue = queue.Queue(
        maxsize=m1.ingress_queue_capacity
    )

    # ----------------------------------------------------
    # 3. CREATE PRODUCER
    # ----------------------------------------------------

    use_pacing = (
        False
        if args.no_pace
        else m1.pace
    )

    producer = RequestProducer(
        m1=m1,
        ingress_queue=ingress_queue,
        max_requests=limit,
        pace=use_pacing,
        overflow_policy=m1.overflow_policy
    )

    print("\n" + "=" * 88)
    print("PRO-IDS | M1 OPEN-LOOP FLOW REQUEST GENERATION")
    print("=" * 88)

    print(f"Source mode          : {m1.source_mode}")
    print(f"Configured limit     : {limit}")
    print(f"Arrival mode         : {m1.arrival_mode}")
    print(f"Arrival rate         : {m1.rate_per_sec}")
    print(f"Pacing enabled       : {use_pacing}")
    print(f"Ingress queue        : {m1.ingress_queue_capacity}")
    print(f"Overflow policy      : {m1.overflow_policy}")
    print(f"Consumer delay       : {args.consumer_delay_ms:.3f} ms")

    print("\nFIRST ADMITTED REQUESTS")

    # ----------------------------------------------------
    # 4. START PRODUCER
    # ----------------------------------------------------

    producer.start()

    consumed = 0
    expired_at_dequeue = 0
    feature_ready_to_dequeue_ms: list[float] = []

    preview_count = min(
        5,
        limit if limit is not None else 5
    )

    try:

        while True:

            try:

                request = ingress_queue.get(
                    timeout=0.05
                )
                dequeued_at_mono = time.perf_counter()

            except queue.Empty:

                if producer.done_event.is_set():
                    break

                continue

            consumed += 1
            feature_ready_to_dequeue_ms.append(
                (dequeued_at_mono - request.t0_mono) * 1000.0
            )
            if dequeued_at_mono >= request.deadline_at_mono:
                expired_at_dequeue += 1

            if consumed <= preview_count:

                print(
                    f"\nRequest ID : {request.request_id}"
                )

                print(
                    f"Label      : {request.true_label}"
                )

                print(
                    f"Feature dim: {request.x.shape}"
                )

                print(
                    f"Deadline   : "
                    f"{request.deadline_budget_ms:.3f} ms"
                )

                print(
                    f"Size       : "
                    f"{request.request_size_bytes:.1f} bytes"
                )

                print(
                    f"Arrival    : "
                    f"{request.scheduled_arrival_s:.6f} s"
                )

                print(
                    f"Remaining deadline at dequeue: "
                    f"{request.remaining_deadline_ms(dequeued_at_mono):.3f} ms"
                )

            # Simulate downstream processing time.
            if args.consumer_delay_ms > 0:

                time.sleep(
                    args.consumer_delay_ms / 1000.0
                )

            ingress_queue.task_done()

    except KeyboardInterrupt:

        print("\nInterrupted by user.")

        producer.stop()

    finally:

        producer.join(
            raise_error=False
        )

    # ----------------------------------------------------
    # 5. RESULTS
    # ----------------------------------------------------

    m1_summary = m1.summary()

    producer_summary = producer.summary()

    print("\n" + "=" * 88)
    print("M1 SOURCE SUMMARY")
    print("=" * 88)

    for key, value in m1_summary.items():

        print(f"{key:32s}: {value}")

    print("\n" + "=" * 88)
    print("M1 PRODUCER SUMMARY")
    print("=" * 88)

    for key, value in producer_summary.items():

        print(f"{key:32s}: {value}")

    print("\n" + "=" * 88)
    print("INGRESS CONSUMER SUMMARY")
    print("=" * 88)

    print(f"{'requests_consumed':32s}: {consumed}")

    print(
        f"{'queue_remaining':32s}: "
        f"{ingress_queue.qsize()}"
    )

    print(f"{'expired_at_dequeue':32s}: {expired_at_dequeue}")

    if consumed:
        expired_ratio = expired_at_dequeue / consumed * 100.0
        print(f"{'expired_at_dequeue_ratio':32s}: {expired_ratio:.2f}%")

        percentiles = np.percentile(feature_ready_to_dequeue_ms, [50, 95, 99])
        for percentile, elapsed_ms in zip((50, 95, 99), percentiles):
            name = f"t0_to_dequeue_p{percentile}_ms"
            print(f"{name:32s}: {elapsed_ms:.3f}")
    else:
        print(f"{'expired_at_dequeue_ratio':32s}: n/a")
        for percentile in (50, 95, 99):
            name = f"t0_to_dequeue_p{percentile}_ms"
            print(f"{name:32s}: n/a")

    admitted = producer.stats.requests_admitted

    consumed_ratio = (
        consumed / admitted * 100.0
        if admitted > 0
        else 0.0
    )

    print(
        f"{'consumer_completion_ratio':32s}: "
        f"{consumed_ratio:.2f}%"
    )

    print("\n" + "=" * 88)

    return (
        1
        if producer.error is not None
        else 0
    )


if __name__ == "__main__":

    raise SystemExit(main())
