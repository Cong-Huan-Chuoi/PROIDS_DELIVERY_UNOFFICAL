# -*- coding: utf-8 -*-
"""
PRO-IDS / CICIDS2017v2
M1-M2-M3-M4 integration runner.

B9: Decision-only integration.
M5 execution is intentionally excluded.
"""

from __future__ import annotations

import argparse
import logging
import queue
import tempfile
import time

from collections import Counter
from pathlib import Path

import numpy as np
import yaml

from M1.module import M1Module
from M1.request_producer import RequestProducer

from M2 import SystemMonitor
from M3 import PredictorManager
from M4 import M4Controller, Action


PROJECT_ROOT = Path(__file__).resolve().parent


# ============================================================
# CONFIGURATION
# ============================================================

def parse_args():

    parser = argparse.ArgumentParser(
        description="PRO-IDS M1-M4 Integration"
    )

    parser.add_argument(
        "--config",
        default="config.edge.yaml"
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
        "--csv",
        type=Path,
        default=None
    )

    parser.add_argument(
        "--source",
        choices=("csv", "stdin"),
        default="csv"
    )

    parser.add_argument(
        "--mode",
        choices=("runtime", "controlled"),
        default="runtime"
    )

    args = parser.parse_args()

    if args.preview <= 0:
        parser.error("--preview must be > 0")

    if args.source == "stdin":

        if not args.full:
            parser.error(
                "--source stdin requires --full"
            )

        if args.csv is not None:
            parser.error(
                "--csv cannot be used with --source stdin"
            )

        if args.mode != "controlled":
            parser.error(
                "Live stdin currently requires "
                "--mode controlled. "
                "Runtime telemetry requires M5 integration."
            )

    return args


def load_config(args):

    config_path = Path(args.config)

    if not config_path.is_absolute():
        config_path = PROJECT_ROOT / config_path

    with config_path.open(
        "r",
        encoding="utf-8"
    ) as file:

        config = yaml.safe_load(file)

    for section in ("m1", "m2", "m3", "m4"):

        if section not in config:
            raise ValueError(
                f"Missing config section: {section}"
            )

    # Configure the selected source in memory.
    # Production YAML is not modified.

    input_config = config["m1"]["input"]
    arrival_config = config["m1"]["arrival"]

    input_config["mode"] = args.source
    input_config["repeat_source"] = False

    if args.source == "csv":

        if args.csv is not None:
            input_config["csv_path"] = str(
                args.csv.resolve()
            )

        csv_path = Path(input_config["csv_path"])

        if not csv_path.is_absolute():
            csv_path = PROJECT_ROOT / csv_path

        if not csv_path.is_file():
            raise FileNotFoundError(csv_path)

        input_config["csv_path"] = str(csv_path)

        if not args.full:
            input_config["num_requests"] = args.preview

        if args.no_pace:
            arrival_config["pace"] = False

    elif args.source == "stdin":

        # Read the complete NDJSON stream until EOF.
        input_config["num_requests"] = None

        if config["m1"]["preprocessing"][
            "input_representation"
        ] != "raw":
            raise ValueError(
                "Live CICFlowMeter requires raw input"
            )

        # Preserve actual flow arrival timing.
        arrival_config["mode"] = "unpaced"
        arrival_config["rate_per_sec"] = None
        arrival_config["pace"] = False
        arrival_config["open_loop"] = True

    else:
        raise ValueError(
            f"Unsupported source: {args.source}"
        )

    # Isolate integration logs from production logs.

    if args.source == "stdin":

        run_stamp = time.strftime("%Y%m%d_%H%M%S")
        run_suffix = time.time_ns()

        log_root = (
            f"results/B9/live_m1_m4/"
            f"{args.mode}_{run_stamp}_{run_suffix}"
        )

    else:

        # Preserve existing CSV regression log paths.
        log_root = f"results/B9/{args.mode}"

    config["m2"]["logging"]["output_dir"] = (
        f"{log_root}/M2"
    )

    config["m4"]["logger"]["path"] = (
        f"{log_root}/M4/m4_decisions.jsonl"
    )

    return config, config_path


# ============================================================
# REPORTING
# ============================================================

def print_section(title):

    print()
    print("=" * 100)
    print(title)
    print("=" * 100)


def print_mapping(mapping):

    for key, value in mapping.items():

        print(f"{key:36s}: {value}")


def print_latency_summary(name, values):

    print_section(name)

    if not values:

        print("No samples")
        return

    values = np.asarray(
        values,
        dtype=np.float64
    )

    print(f"Samples : {values.size}")
    print(f"Mean    : {values.mean():.6f} ms")
    print(f"P50     : {np.percentile(values, 50):.6f} ms")
    print(f"P95     : {np.percentile(values, 95):.6f} ms")
    print(f"P99     : {np.percentile(values, 99):.6f} ms")
    print(f"Max     : {values.max():.6f} ms")


# ============================================================
# INTEGRATION
# ============================================================

def build_controlled_state(config):
    """
    Synthetic test fixture.

    Never publish these values as measured M2 telemetry.
    The measured source token is used only to exercise
    the strict M3 input contract in controlled testing.
    """

    state = {
        "timestamp": time.time(),
        "timestamp_mono": time.perf_counter(),

        "q_e": 0,
        "q_c": 0,

        "u_e": 20.0,
        "u_c": 20.0,

        "lambda_hat": 100.0,
        "mu_e_hat": 500.0,
        "mu_c_hat": 500.0,

        "rtt_ms": 50.0,
        "rtt_source": "measured",
        "tau_hat_bps": 100_000_000.0,

        "n_c": 0,
        "h_c_ms": 1.0,

        "q_c_is_proxy": False,

        "is_synthetic": True,
        "test_mode": "B9_CONTROLLED",
    }

    status = {
        "edge_available": True,
        "cloud_available": True,

        "edge_service_ok": True,
        "cloud_service_ok": True,
        "cloud_telemetry_ok": True,

        "q_e": state["q_e"],
        "q_c": state["q_c"],

        "active_e": 0,
        "active_c": 0,

        "q_c_is_proxy": False,

        "n_c": state["n_c"],

        "cloud_max_outstanding": (
            config["m2"]["cloud"]["max_outstanding"]
        ),

        "h_c_ms": state["h_c_ms"],
        "rtt_ms": state["rtt_ms"],
        "tau_hat_bps": state["tau_hat_bps"],

        "is_synthetic": True,
        "test_mode": "B9_CONTROLLED",
    }

    return state, status


def run_integration(config, config_path, args):

    print_section(
        "PRO-IDS | B9 M1-M4 INTEGRATION"
    )

    print("Project root :", PROJECT_ROOT)
    print("Config       :", config_path)
    print("Mode         :", args.mode.upper())

    if args.mode == "controlled":
        print("Telemetry    : SYNTHETIC TEST FIXTURE")
        print("Measurement  : NOT REAL NETWORK DATA")
    print("M5 execution : DISABLED")
    print("Input source :", args.source.upper())

    if args.source == "csv":
        print(
            "Input CSV    :",
            config["m1"]["input"]["csv_path"]
        )
    else:
        print("Input stream : NDJSON via stdin")
        print("Termination  : EOF")
        print("Arrival      : LIVE / UNPACED")

    print(
        "Decision log :",
        config["m4"]["logger"]["path"]
    )

    # --------------------------------------------------------
    # INITIALIZE M1
    # --------------------------------------------------------

    # M1Module currently accepts a YAML path.
    # Use a temporary config beside the original project config
    # so relative project paths retain their expected base.

    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".yaml",
        prefix=".b9_runtime_",
        dir=PROJECT_ROOT,
        encoding="utf-8",
        delete=False
    ) as file:

        yaml.safe_dump(
            config,
            file,
            sort_keys=False
        )

        temporary_config = Path(file.name)

    try:

        m1 = M1Module(temporary_config)

        if args.source == "stdin":
            limit = None
        else:
            limit = (
                m1.max_requests
                if args.full
                else args.preview
            )

        ingress_queue = queue.Queue(
            maxsize=m1.ingress_queue_capacity
        )

        producer = RequestProducer(
            m1=m1,
            ingress_queue=ingress_queue,
            max_requests=limit,
            pace=m1.pace,
            overflow_policy=m1.overflow_policy
        )

        print("[PASS] M1 initialized")

        # ----------------------------------------------------
        # INITIALIZE M2
        # ----------------------------------------------------

        m2 = SystemMonitor(config)

        print("[PASS] M2 initialized")

        # ----------------------------------------------------
        # INITIALIZE M3
        # ----------------------------------------------------

        m3 = PredictorManager(
            config=config,
            project_root=PROJECT_ROOT
        )

        print("[PASS] M3 initialized")

        # ----------------------------------------------------
        # INITIALIZE M4
        # ----------------------------------------------------

        m4 = M4Controller(
            config=config,
            system_monitor=m2,
            predictor_manager=m3
        )

        print("[PASS] M4 initialized")

        # ----------------------------------------------------
        # STATISTICS
        # ----------------------------------------------------

        consumed = 0
        decision_errors = 0
        expired_at_dequeue = 0
        expired_at_decision = 0

        service_counts = Counter()
        service_action_counts = Counter()

        action_counts = Counter()
        reason_counts = Counter()

        queue_wait_ms = []
        decision_latency_ms = []
        total_latency_ms = []

        producer_started = False
        monitor_started = False

        # ----------------------------------------------------
        # START PIPELINE
        # ----------------------------------------------------

        print_section("INITIAL RUNTIME STATE")

        try:

            if args.mode == "runtime":

                m2.start()
                monitor_started = True

                print("SystemState:")
                print(m2.get_state())

                print("Route status:")
                print(m2.route_status())

            else:

                state, status = build_controlled_state(
                    config
                )

                print("Controlled SystemState:")
                print(state)

                print("Controlled route status:")
                print(status)

                print(
                    "M2 live sampling disabled "
                    "for controlled testing."
                )

            print_section("REQUEST PROCESSING")

            start = time.perf_counter()

            producer.start()
            producer_started = True

            if args.source == "stdin":
                print(
                    "[LIVE] READY - waiting for NDJSON",
                    flush=True
                )

            while True:

                try:

                    request = ingress_queue.get(
                        timeout=0.05
                    )

                except queue.Empty:

                    if producer.done_event.is_set():
                        break

                    continue

                dequeued_at = time.perf_counter()

                consumed += 1

                queue_wait_ms.append(
                    max(
                        0.0,
                        (dequeued_at - request.t0_mono)
                        * 1000.0
                    )
                )

                if dequeued_at >= request.deadline_at_mono:
                    expired_at_dequeue += 1

                try:

                    # Record arrival at the decision stage.
                    # No detector queue or service event is
                    # generated because M5 is not executing.

                    if args.mode == "runtime":

                        m2.on_arrival(
                            request.request_id
                        )

                    decision_start = time.perf_counter()

                    # M4 obtains M2 state and calls M3.
                    # Do not call M3 separately.

                    if args.mode == "controlled":

                        state, status = build_controlled_state(
                            config
                        )

                        decision = m4.decide(
                            request=request,
                            system_state=state,
                            route_status=status
                        )

                    else:

                        decision = m4.decide(request)

                    decision_end = time.perf_counter()

                    decision_latency_ms.append(
                        (decision_end - decision_start)
                        * 1000.0
                    )

                    total_latency_ms.append(
                        (decision_end - request.t0_mono)
                        * 1000.0
                    )

                    action_name = decision.action.name

                    reason = str(decision.reason)

                    action_counts[action_name] += 1
                    reason_counts[reason] += 1

                    if decision_end >= request.deadline_at_mono:
                        expired_at_decision += 1

                    service = str(
                        request.metadata.get(
                            "service", "unknown"
                        )
                    )

                    service_counts[service] += 1

                    service_action_counts[
                        (service, action_name)
                    ] += 1

                    if (
                        args.source == "stdin"
                        and consumed % 500 == 0
                    ):
                        print(
                            f"[PROGRESS] consumed={consumed} "
                            f"EDGE={action_counts['EDGE']} "
                            f"CLOUD={action_counts['CLOUD']} "
                            f"REJECT={action_counts['REJECT']} "
                            f"queue={ingress_queue.qsize()} "
                            f"dropped={producer.stats.requests_dropped} "
                            f"errors={decision_errors}",
                            flush=True
                        )

                    if reason == "m4_decision_error":
                        decision_errors += 1

                    if consumed <= 5:

                        print()
                        print("-" * 80)

                        print(
                            "Request ID:",
                            request.request_id
                        )

                        print(
                            "Feature shape:",
                            request.x.shape
                        )

                        print(
                            "Request bytes:",
                            request.request_size_bytes
                        )

                        print(
                            "Deadline budget:",
                            request.deadline_budget_ms
                        )

                        print(
                            "Action:",
                            action_name
                        )

                        print(
                            "Reason:",
                            reason
                        )

                        print(
                            "Decision latency:",
                            f"{decision_latency_ms[-1]:.6f} ms"
                        )

                        print(
                            "Decision object:",
                            decision
                        )

                    # IMPORTANT:
                    # EDGE/CLOUD are decisions only.
                    # No on_enqueue/on_start/on_complete.
                    # No on_network_transfer.
                    # No simulated detector completion.

                finally:

                    ingress_queue.task_done()

            elapsed = time.perf_counter() - start

        finally:

            try:

                if producer_started:

                    producer.stop()

                    if args.source == "stdin":

                        # A producer blocked on stdin cannot
                        # be interrupted by stop_event alone.
                        # Normal shutdown still waits for EOF.

                        joined = producer.join(
                            timeout=5.0,
                            raise_error=False
                        )

                        if not joined:
                            logging.error(
                                "Producer is still waiting for stdin. "
                                "Stop CICFlowMeter to deliver EOF."
                            )

                    else:

                        producer.join(
                            raise_error=False
                        )

            finally:

                if monitor_started:
                    m2.stop()

        # ----------------------------------------------------
        # RESULTS
        # ----------------------------------------------------

        print_section("M1 SOURCE SUMMARY")

        print_mapping(m1.summary())

        print_section("M1 PRODUCER SUMMARY")

        print_mapping(producer.summary())

        print_section("M1-M4 INTEGRATION SUMMARY")

        m1_summary = m1.summary()

        emitted = int(
            m1_summary["requests_emitted"]
        )

        offered = producer.stats.requests_offered
        admitted = producer.stats.requests_admitted
        dropped = producer.stats.requests_dropped

        print(f"M1 requests emitted   : {emitted}")
        print(f"Requests offered      : {offered}")
        print(f"Requests dropped      : {dropped}")

        drop_rate = (
            100.0 * dropped / offered
            if offered > 0
            else 0.0
        )

        print(f"Ingress drop rate     : {drop_rate:.6f}%")

        print(f"Requests admitted     : {admitted}")
        print(f"Requests consumed     : {consumed}")
        print(f"Queue remaining       : {ingress_queue.qsize()}")
        print(f"Expired at dequeue    : {expired_at_dequeue}")
        print(f"Expired at decision   : {expired_at_decision}")
        print(f"Decision errors       : {decision_errors}")
        print(f"Producer error        : {producer.error}")
        print(f"Duration              : {elapsed:.6f} s")

        throughput = (
            consumed / elapsed
            if elapsed > 0
            else 0.0
        )

        print(f"Decision throughput   : {throughput:.3f} req/s")

        print_section("ACTION DISTRIBUTION")

        for action in Action:

            print(
                f"{action.name:12s}: "
                f"{action_counts[action.name]}"
            )

        print_section("SERVICE / ACTION DISTRIBUTION")

        print(
            f"{'Service':16s} "
            f"{'Total':>8s} "
            f"{'EDGE':>8s} "
            f"{'CLOUD':>8s} "
            f"{'REJECT':>8s}"
        )

        for service, count in service_counts.most_common():

            edge_count = service_action_counts[
                (service, "EDGE")
            ]

            cloud_count = service_action_counts[
                (service, "CLOUD")
            ]

            reject_count = service_action_counts[
                (service, "REJECT")
            ]

            print(
                f"{service:16s} "
                f"{count:8d} "
                f"{edge_count:8d} "
                f"{cloud_count:8d} "
                f"{reject_count:8d}"
            )

        print_section("DECISION REASONS")

        print_mapping(reason_counts)

        print_latency_summary(
            "FEATURE READY TO DEQUEUE",
            queue_wait_ms
        )

        print_latency_summary(
            "M4 DECISION LATENCY - INCLUDING M3",
            decision_latency_ms
        )

        print_latency_summary(
            "FEATURE READY TO DECISION",
            total_latency_ms
        )

        # ----------------------------------------------------
        # ACCOUNTING CHECK
        # ----------------------------------------------------

        accounting_ok = (
            emitted == offered
            and offered == admitted + dropped
            and admitted == consumed
            and sum(action_counts.values()) == consumed
            and sum(service_counts.values()) == consumed
            and sum(service_action_counts.values()) == consumed
            and ingress_queue.empty()
            and producer.done_event.is_set()
            and not producer.is_alive()
        )

        source_ok = True

        if args.source == "stdin":

            source_ok = (
                m1_summary["source_rows_read"] == emitted
                and m1_summary["invalid_rows_dropped"] == 0
                and m1_summary["standardization_failures"] == 0
                and m1_summary["standardized_requests"] == emitted
                and m1_summary["deadline_assignment_failures"] == 0
                and m1_summary["deadline_assigned_requests"] == emitted
            )

        print_section("VALIDATION")

        print(
            "Request accounting:",
            "PASS" if accounting_ok else "FAIL"
        )

        print(
            "Producer:",
            "PASS" if producer.error is None else "FAIL"
        )

        print(
            "Decision error check:",
            "PASS" if decision_errors == 0 else "FAIL"
        )

        print(
            "Source validation:",
            "PASS" if source_ok else "FAIL"
        )

        print(
            "Ingress loss:",
            "NONE" if dropped == 0 else f"{dropped} requests"
        )

        print("Detector execution: NOT TESTED")
        print("M5 integration    : NOT TESTED")
        if args.mode == "controlled":
            print("Network telemetry : SYNTHETIC")
        else:
            print("Network telemetry : NOT BOOTSTRAPPED")

        if (
            not accounting_ok
            or not source_ok
            or producer.error is not None
            or decision_errors > 0
            or consumed == 0
        ):

            print(f"{args.mode.upper()} result: NOT MET")

            return 1

        print(
            f"{args.mode.upper()} decision loop: COMPLETED"
        )

        if args.mode == "controlled":
            print(
                "Controlled decision loop completed. "
                "Inspect predictions and candidates."
            )
        else:
            print(
                "Full predictor integration: "
                "NOT YET VERIFIED"
            )

        return 0

    finally:

        temporary_config.unlink(
            missing_ok=True
        )


# ============================================================
# ENTRY POINT
# ============================================================

def main():

    args = parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format=(
            "%(asctime)s %(levelname)s "
            "%(name)s: %(message)s"
        )
    )

    config, config_path = load_config(args)

    return run_integration(
        config,
        config_path,
        args
    )


if __name__ == "__main__":

    raise SystemExit(main())