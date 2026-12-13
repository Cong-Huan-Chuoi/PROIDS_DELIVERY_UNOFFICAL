"""
M2/M2_stress_test.py

Concurrent stress test for the revised PRO-IDS M2.

Run:

    python -m M2.M2_stress_test

The test simulates:
    - Request upload
    - Cloud queue waiting
    - Cloud inference
    - Response download

RTT:

    edge_round_trip_ms - cloud_residence_ms

This is a local simulation, not a measurement of a physical link.
"""

from __future__ import annotations

import queue
import random
import sys
import threading
import time

from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]

if str(PROJECT_ROOT) not in sys.path:

    sys.path.insert(
        0,
        str(PROJECT_ROOT)
    )


from M2 import SystemMonitor


# =============================================================
# WORKLOAD CONFIGURATION
# =============================================================

TOTAL_REQUESTS = 600

ARRIVAL_RATE = 500.0

EDGE_WORKERS = 4
EDGE_QUEUE_CAPACITY = 200

CLOUD_WORKERS = 12
CLOUD_QUEUE_CAPACITY = 600

EDGE_INFERENCE_MS = 50.0
CLOUD_INFERENCE_MS = 30.0

# Simulated one-way transport delays.
UPLOAD_DELAY_MS = 1.0
DOWNLOAD_DELAY_MS = 1.0

REQUEST_BODY_BYTES = 1600
RESPONSE_BODY_BYTES = 160

SAMPLING_INTERVAL_MS = 100

EMA_ALPHA = 0.3

RANDOM_SEED = 2026


OUTPUT_DIR = (
    PROJECT_ROOT
    / "results"
    / "M2_stress_test"
)


# =============================================================
# M2 CONFIGURATION
# =============================================================

M2_CONFIG = {

    "enabled": True,

    "sampling_interval_ms": SAMPLING_INTERVAL_MS,

    "ema": {

        "enabled": True,

        "alpha": EMA_ALPHA,
    },

    "utilization": {

        "source": "system_cpu",
    },

    "edge": {

        "enabled": True,

        "workers": EDGE_WORKERS,

        "queue_capacity": EDGE_QUEUE_CAPACITY,
    },

    "cloud": {

        "enabled": True,

        "workers": CLOUD_WORKERS,

        "queue_capacity": CLOUD_QUEUE_CAPACITY,

        "max_outstanding": (
            CLOUD_WORKERS + CLOUD_QUEUE_CAPACITY
        ),

        "queue_mode": "events",
    },

    "network": {

        # Initial seed only.
        # Actual RTT is learned from completed transactions.

        "initial_rtt_ms": 5.0,
    },

    "state": {

        "max_history": 1000,

        "max_cloud_telemetry_age_ms": 1500.0,

        "unknown_cloud_age_ms": 2000.0,
    },

    "logging": {

        "enabled": True,

        "format": "jsonl",

        "filename": "m2_stress.jsonl",

        "output_dir": str(OUTPUT_DIR),
    },
}


# =============================================================
# RUNTIME OBJECTS
# =============================================================

edge_queue = queue.Queue(
    maxsize=EDGE_QUEUE_CAPACITY
)

cloud_queue = queue.Queue(
    maxsize=CLOUD_QUEUE_CAPACITY
)

monitor = SystemMonitor(
    M2_CONFIG
)


stats_lock = threading.Lock()

test_stats: dict[str, int] = {

    "generated": 0,

    "accepted_edge": 0,

    "accepted_cloud": 0,

    "dropped_edge": 0,

    "dropped_cloud": 0,

    "completed_edge": 0,

    "completed_cloud": 0,

    "valid_network_samples": 0,
}


peak_state: dict[str, float | int] = {

    "q_e": 0,

    "q_c": 0,

    "active_e": 0,

    "active_c": 0,

    "u_e": 0.0,

    "u_c": 0.0,
}


# =============================================================
# WORKER FUNCTION
# =============================================================

def worker_loop(
    node: str,
    request_queue: queue.Queue,
    worker_id: int
) -> None:

    """
    Simulate one Edge or Cloud worker.

    Report:
        on_start
        on_inference_complete
        on_network_transfer
        on_cloud_terminal
    """

    rng = random.Random(
        RANDOM_SEED + worker_id
    )

    base_service_ms = (
        EDGE_INFERENCE_MS
        if node == "edge"
        else CLOUD_INFERENCE_MS
    )

    while True:

        try:

            request = request_queue.get(
                timeout=0.2
            )

        except queue.Empty:

            continue

        # Shutdown signal.
        if request is None:

            request_queue.task_done()

            break

        request_id = request["request_id"]

        monitor.on_start(
            node=node,
            request_id=request_id
        )

        # -----------------------------------------------------
        # DETECTOR INFERENCE
        # -----------------------------------------------------

        inference_start = time.perf_counter()

        jitter = rng.uniform(
            -0.10,
            0.10
        )

        target_service_ms = (
            base_service_ms * (1.0 + jitter)
        )

        time.sleep(
            target_service_ms / 1000.0
        )

        inference_end = time.perf_counter()

        service_ms = (
            inference_end - inference_start
        ) * 1000.0

        # -----------------------------------------------------
        # EDGE COMPLETION
        # -----------------------------------------------------

        if node == "edge":

            monitor.on_complete(
                node="edge",
                service_ms=service_ms,
                request_id=request_id
            )

            with stats_lock:

                test_stats["completed_edge"] += 1

        # -----------------------------------------------------
        # CLOUD COMPLETION AND RESPONSE TRANSFER
        # -----------------------------------------------------

        else:

            # Cloud residence:
            # Complete request arrival -> response ready.
            #
            # Includes Cloud queue waiting and inference.

            cloud_residence_ms = (
                inference_end
                - request["cloud_arrival_mono"]
            ) * 1000.0

            # Detector worker is released at inference completion.
            # n_c remains active while response travels to Edge.

            monitor.on_inference_complete(
                node="cloud",
                service_ms=service_ms,
                request_id=request_id
            )

            # Simulate Cloud -> Edge response transfer.

            time.sleep(
                DOWNLOAD_DELAY_MS / 1000.0
            )

            response_received_mono = time.perf_counter()

            # Edge round-trip:
            # Before request upload -> response received.

            edge_round_trip_ms = (
                response_received_mono
                - request["edge_dispatch_mono"]
            ) * 1000.0

            valid = monitor.on_network_transfer(

                bytes_sent=request["request_body_bytes"],

                bytes_received=request["response_body_bytes"],

                edge_round_trip_ms=edge_round_trip_ms,

                cloud_residence_ms=cloud_residence_ms,

                success=True,

                request_id=request_id
            )

            # Response has returned to Edge.
            # Cloud request is now terminal.

            monitor.on_cloud_terminal(
                request_id
            )

            with stats_lock:

                test_stats["completed_cloud"] += 1

                if valid:

                    test_stats["valid_network_samples"] += 1

        request_queue.task_done()


# =============================================================
# REQUEST PRODUCER
# =============================================================

def producer_loop() -> None:

    """
    Generate requests open-loop at a constant rate.

    Distribution:
        60% Edge
        40% Cloud
    """

    interval = 1.0 / ARRIVAL_RATE

    start_mono = time.perf_counter()

    for index in range(TOTAL_REQUESTS):

        scheduled_mono = (
            start_mono + index * interval
        )

        wait_s = (
            scheduled_mono - time.perf_counter()
        )

        if wait_s > 0.0:

            time.sleep(wait_s)

        request_id = f"stress_{index:06d}"

        node = (
            "edge"
            if index % 5 < 3
            else "cloud"
        )

        target_queue = (
            edge_queue
            if node == "edge"
            else cloud_queue
        )

        request: dict[str, Any] = {

            "request_id": request_id,

            "request_body_bytes": REQUEST_BODY_BYTES,

            "response_body_bytes": RESPONSE_BODY_BYTES,
        }

        # -----------------------------------------------------
        # M1 ARRIVAL EVENT
        # -----------------------------------------------------

        monitor.on_arrival(
            request_id=request_id
        )

        with stats_lock:

            test_stats["generated"] += 1

        # -----------------------------------------------------
        # CLOUD DISPATCH AND UPLOAD
        # -----------------------------------------------------

        if node == "cloud":

            request["edge_dispatch_mono"] = (
                time.perf_counter()
            )

            # Start n_c BEFORE upload.

            monitor.on_cloud_dispatch(
                request_id
            )

            # Edge -> Cloud request transfer.

            time.sleep(
                UPLOAD_DELAY_MS / 1000.0
            )

            request["cloud_arrival_mono"] = (
                time.perf_counter()
            )

        # -----------------------------------------------------
        # QUEUE REGISTRATION
        # -----------------------------------------------------

        monitor.on_enqueue(
            node=node,
            request_id=request_id
        )

        try:

            target_queue.put_nowait(
                request
            )

            with stats_lock:

                if node == "edge":

                    test_stats["accepted_edge"] += 1

                else:

                    test_stats["accepted_cloud"] += 1

        except queue.Full:

            # Roll back queue reservation.
            # Cloud request rejected before execution is terminal.

            monitor.on_drop(
                node=node,
                request_id=request_id,
                was_queued=True,
                cloud_terminal=True
            )

            with stats_lock:

                if node == "edge":

                    test_stats["dropped_edge"] += 1

                else:

                    test_stats["dropped_cloud"] += 1


# =============================================================
# STATE OBSERVER
# =============================================================

def observer_loop(
    stop_event: threading.Event
) -> None:

    """Track peak queue, active-worker and CPU values."""

    while not stop_event.is_set():

        state = monitor.get_state()

        with stats_lock:

            for key in peak_state:

                peak_state[key] = max(
                    peak_state[key],
                    state.get(key, 0)
                )

        stop_event.wait(0.02)


# =============================================================
# PRINT UTILITIES
# =============================================================

def print_state(
    state: dict[str, Any]
) -> None:

    fields = (

        "q_e",

        "q_c",

        "active_e",

        "active_c",

        "u_e",

        "u_c",

        "lambda_hat",

        "mu_e_hat",

        "mu_c_hat",

        "rtt_ms",

        "tau_hat_bps",

        "n_c",

        "h_c_ms",

        "network_samples",

        "invalid_network_samples",
    )

    for key in fields:

        value = state.get(key)

        if isinstance(value, float):

            print(
                f"{key:28s}: {value:.4f}"
            )

        else:

            print(
                f"{key:28s}: {value}"
            )


def print_section(
    title: str
) -> None:

    print()

    print("=" * 88)

    print(title)

    print("=" * 88)


# =============================================================
# MAIN
# =============================================================

def main() -> None:

    print_section(
        "M2 - NETWORK-AWARE SYSTEM MONITOR STRESS TEST"
    )

    print(f"Requests          : {TOTAL_REQUESTS}")
    print(f"Arrival rate      : {ARRIVAL_RATE:.1f} req/s")
    print(f"Edge workers      : {EDGE_WORKERS}")
    print(f"Cloud workers     : {CLOUD_WORKERS}")
    print(f"Upload delay      : {UPLOAD_DELAY_MS:.2f} ms")
    print(f"Download delay    : {DOWNLOAD_DELAY_MS:.2f} ms")

    print(
        "RTT definition    : edge_round_trip - cloud_residence"
    )

    monitor.start()

    worker_threads = []

    # ---------------------------------------------------------
    # EDGE WORKERS
    # ---------------------------------------------------------

    for worker_id in range(EDGE_WORKERS):

        thread = threading.Thread(
            target=worker_loop,
            args=(
                "edge",
                edge_queue,
                worker_id
            ),
            daemon=True
        )

        thread.start()

        worker_threads.append(thread)

    # ---------------------------------------------------------
    # CLOUD WORKERS
    # ---------------------------------------------------------

    for worker_id in range(CLOUD_WORKERS):

        thread = threading.Thread(
            target=worker_loop,
            args=(
                "cloud",
                cloud_queue,
                worker_id + EDGE_WORKERS
            ),
            daemon=True
        )

        thread.start()

        worker_threads.append(thread)

    # ---------------------------------------------------------
    # OBSERVER
    # ---------------------------------------------------------

    observer_stop = threading.Event()

    observer = threading.Thread(
        target=observer_loop,
        args=(observer_stop,),
        daemon=True
    )

    observer.start()

    # ---------------------------------------------------------
    # PRODUCER
    # ---------------------------------------------------------

    producer = threading.Thread(
        target=producer_loop,
        daemon=True
    )

    producer.start()

    producer.join()

    # Wait for all admitted jobs.

    edge_queue.join()

    cloud_queue.join()

    # ---------------------------------------------------------
    # STOP WORKERS
    # ---------------------------------------------------------

    for _ in range(EDGE_WORKERS):

        edge_queue.put(None)

    for _ in range(CLOUD_WORKERS):

        cloud_queue.put(None)

    for thread in worker_threads:

        thread.join(timeout=2.0)

    # ---------------------------------------------------------
    # STOP OBSERVER
    # ---------------------------------------------------------

    observer_stop.set()

    observer.join(timeout=1.0)

    # ---------------------------------------------------------
    # FINAL STATE
    # ---------------------------------------------------------

    monitor.sample_once()

    final_state = monitor.get_state()

    summary = monitor.summary()

    monitor.stop()

    # ---------------------------------------------------------
    # REPORT
    # ---------------------------------------------------------

    print_section("WORKLOAD STATISTICS")

    with stats_lock:

        for key, value in test_stats.items():

            print(
                f"{key:28s}: {value}"
            )

    print_section("PEAK OBSERVATIONS")

    with stats_lock:

        for key, value in peak_state.items():

            print(
                f"{key:28s}: {value}"
            )

    print_section("FINAL M2 STATE")

    print_state(final_state)

    print_section("NETWORK MEASUREMENT CHECK")

    print(
        f"RTT source                   : {final_state['rtt_source']}"
    )

    print(
        f"Initial seed RTT             : "
        f"{M2_CONFIG['network']['initial_rtt_ms']:.4f} ms"
    )

    print(
        f"Measured network samples     : "
        f"{summary['network_samples']}"
    )

    print(
        f"Invalid timing samples       : "
        f"{summary['invalid_network_samples']}"
    )

    if summary["last_network_sample"] is not None:

        last = summary["last_network_sample"]

        print(
            f"Last edge round-trip         : "
            f"{last['edge_round_trip_ms']:.4f} ms"
        )

        print(
            f"Last Cloud residence         : "
            f"{last['cloud_residence_ms']:.4f} ms"
        )

        print(
            f"Last derived network RTT     : "
            f"{last['rtt_ms']:.4f} ms"
        )

        print(
            f"Last transfer goodput        : "
            f"{last['goodput_sample_bps']:.2f} bit/s"
        )

    print(
        f"EMA effective goodput        : "
        f"{summary['tau_hat_bps']:.2f} bit/s"
    )

    print(
        f"Cloud outstanding at end     : "
        f"{summary['cloud_outstanding']}"
    )

    print(
        f"JSONL output                 : "
        f"{monitor.log_path}"
    )


if __name__ == "__main__":

    main()