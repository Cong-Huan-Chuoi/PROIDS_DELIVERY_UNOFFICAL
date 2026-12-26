# -*- coding: utf-8 -*-
"""Run the complete M1 -> M2/M3/M4 -> M5 pipeline."""
from __future__ import annotations

import argparse
import copy
import json
import tempfile
from pathlib import Path

import yaml

from M5.module import M5Runner


def build_smoke_config(source_config: Path, destination_dir: Path, requests: int, deadline_ms: float) -> Path:
    """Create a temporary synthetic config without editing config.yaml."""
    with source_config.open("r", encoding="utf-8") as stream:
        config = yaml.safe_load(stream) or {}
    config = copy.deepcopy(config)

    config.setdefault("m1", {}).setdefault("input", {})["mode"] = "synthetic"
    config["m1"]["input"]["num_requests"] = int(requests)
    config["m1"]["input"]["default_deadline_ms"] = float(deadline_ms)
    # The synthetic M1 source emits a fixed deadline_budget_ms=12.0 in its row.
    # Use a deliberately absent column so M1 exercises its documented fallback.
    config["m1"]["input"]["deadline_column"] = "__m5_smoke_deadline_fallback__"
    config["m1"].setdefault("arrival", {})["mode"] = "unpaced"
    config["m1"]["arrival"]["pace"] = False
    config["m1"]["arrival"]["open_loop"] = False

    # Synthetic smoke runs should not be mixed into the production offline
    # latency-retraining collection.
    training = config.setdefault("m3", {}).setdefault("latency", {}).setdefault("training_data", {})
    training["enabled"] = False

    # Keep runtime test logs isolated from the project's normal results.
    config.setdefault("m2", {}).setdefault("logging", {})["output_dir"] = str(destination_dir / "m2")
    config["m2"]["logging"]["filename"] = "m2_monitoring.jsonl"
    config.setdefault("m4", {}).setdefault("logger", {})["path"] = str(destination_dir / "m4_decisions.jsonl")

    destination_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", prefix=".m5_smoke_",
        dir=source_config.parent, encoding="utf-8", delete=False,
    )
    with handle:
        yaml.safe_dump(config, handle, allow_unicode=True, sort_keys=False)
    return Path(handle.name)


def evaluate_run_exit(summary):
    """Validate experiment completion independently of DMR."""

    failures = []

    if not isinstance(summary, dict):
        return 2, ["invalid_summary"]

    if summary.get("thread_errors"):
        failures.append("worker_thread_errors")

    accounting = summary.get("accounting_checks")

    if not isinstance(accounting, dict):
        failures.append("missing_accounting_checks")

    elif accounting.get("passed") is not True:
        failures.append("request_accounting_failed")

        for check in accounting.get("failed_checks") or []:
            failures.append(
                f"accounting:{check}"
            )

    request_accounting = summary.get(
        "request_accounting"
    )

    if not isinstance(request_accounting, dict):
        failures.append("missing_request_accounting")

    else:
        offered = request_accounting.get("offered")

        if type(offered) is not int or offered <= 0:
            failures.append("empty_or_invalid_workload")

    if summary.get("metrics_valid") is not True:
        failures.append("invalid_experiment_metrics")

    outcomes = summary.get("execution_outcomes")

    if not isinstance(outcomes, dict):
        failures.append("missing_execution_outcomes")

    else:
        for field in ("unfinished", "unknown_status"):
            value = outcomes.get(field)

            if type(value) is not int or value != 0:
                failures.append(
                    f"invalid_execution_outcome:{field}"
                )

    network = summary.get("network_statistics")

    if not isinstance(network, dict):
        failures.append("missing_network_statistics")

    else:
        for field in (
            "cloud_outstanding_at_end",
            "cloud_remote_state_unknown_records",
        ):
            value = network.get(field)

            if type(value) is not int or value != 0:
                failures.append(
                    f"unresolved_cloud_state:{field}"
                )

    return (2 if failures else 0), failures


def main() -> int:
    parser = argparse.ArgumentParser(description="PRO-IDS end-to-end M1-M5 runner")
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--output-dir", default=None, help="M5 output directory")
    parser.add_argument("--max-requests", type=int, default=None)
    parser.add_argument("--unpaced", action="store_true", help="Disable M1 arrival pacing")
    parser.add_argument("--synthetic-smoke", action="store_true", help="Use M1 synthetic requests for plumbing test only")
    parser.add_argument("--smoke-deadline-ms", type=float, default=1000.0)
    parser.add_argument("--decision-mode", choices=("auto", "risk_only", "latency_only"), default=None)
    parser.add_argument("--force-route", choices=("auto", "edge", "cloud"), default=None)
    args = parser.parse_args()

    config_path = Path(args.config).expanduser().resolve()
    if not config_path.is_file():
        parser.error(f"Config not found: {config_path}")

    output_dir = Path(args.output_dir).expanduser() if args.output_dir else None
    if output_dir is not None and not output_dir.is_absolute():
        output_dir = (config_path.parent / output_dir).resolve()

    effective_config = config_path
    temp_config = None
    if args.synthetic_smoke:
        smoke_count = args.max_requests if args.max_requests is not None else 32
        if smoke_count <= 0:
            parser.error("--max-requests must be > 0")
        smoke_dir = output_dir or (config_path.parent / "results" / "M5_smoke")
        temp_config = build_smoke_config(config_path, smoke_dir, smoke_count, args.smoke_deadline_ms)
        effective_config = temp_config

    try:
        runner = M5Runner(
            effective_config,
            output_dir=output_dir,
            decision_mode=args.decision_mode,
            force_route=args.force_route,
        )
        result = runner.run(
            max_requests=args.max_requests,
            pace=False if args.unpaced or args.synthetic_smoke else None,
        )
        print("\n" + "=" * 78)
        print("PRO-IDS M1 -> M5 RUN FINISHED")
        print("=" * 78)
        print(json.dumps(result.summary, ensure_ascii=False, indent=2, allow_nan=False, default=str))
        print(f"\nRequest log : {result.output_dir / 'm5_requests.csv'}")
        print(f"Summary     : {result.output_dir / 'm5_summary.json'}")
        print(f"Report      : {result.output_dir / 'm5_report.txt'}")
        exit_code, validation_failures = evaluate_run_exit(
            result.summary
        )

        print("\n" + "=" * 78)
        print("FINAL RUN VALIDATION")
        print("=" * 78)

        print(
            "Request accounting :",
            "PASS"
            if result.summary.get(
                "accounting_checks", {}
            ).get("passed") is True
            else "FAIL",
        )

        print(
            "Metrics valid      :",
            result.summary.get("metrics_valid"),
        )

        print(
            "Cloud outstanding  :",
            result.summary.get(
                "network_statistics", {}
            ).get("cloud_outstanding_at_end"),
        )

        print(
            "Remote state unknown:",
            result.summary.get(
                "network_statistics", {}
            ).get("cloud_remote_state_unknown_records"),
        )

        print(
            "Run validation     :",
            "PASS" if exit_code == 0 else "FAIL",
        )

        for reason in validation_failures:
            print(f"  - {reason}")

        print("Exit code          :", exit_code)

        return exit_code
    finally:
        if temp_config is not None:
            temp_config.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
