#!/usr/bin/env python3
"""Aggregate suite results (design v1.1 §11.1, §12).

Reads runs/*/meta.json + validity.json + edge/m5/m5_summary.json,
optionally joined CSV, produces:
  - results_per_run.csv
  - results_per_cell.csv
  - paired_differences.csv
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pandas as pd


RUN_ID_RE = re.compile(r"^(\d+)_([^_]+)_([^_]+)_([^_]+)_(K\w+)_r(\d+)$")

METRIC_COLS = [
    "dmr", "offload_ratio", "edge_ratio", "reject_ratio", "drop_ratio",
    "late_ratio", "tar", "f1_completed", "f1_ontime", "f1_effective",
    "recall_completed", "fpr", "benign_on_time_rate",
    "total_p50", "total_p95", "predec_p50", "predec_p95",
    "decision_overhead_p50", "rtt_p50", "rtt_p95",
    "exceedance_edge", "exceedance_cloud",
    "label_coverage", "pcap_drop", "dmr_short", "dmr_long",
    "flows_peak_per_s", "mean_standardization_ms", "loadavg_start",
]


def parse_run_id(run_id: str) -> dict:
    m = RUN_ID_RE.match(run_id)
    if not m:
        return {"tier": None, "dataset": None, "scenario": None,
                "policy": None, "K_slot": None, "rep": None}
    return {
        "tier": int(m.group(1)),
        "dataset": m.group(2),
        "scenario": m.group(3),
        "policy": m.group(4),
        "K_slot": m.group(5),
        "rep": int(m.group(6)),
    }


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def extract_run_row(run_dir: Path) -> dict:
    run_id = run_dir.name
    parsed = parse_run_id(run_id)
    meta = _load_json(run_dir / "meta.json")
    validity = _load_json(run_dir / "validity.json")
    summary = _load_json(run_dir / "edge" / "m5" / "m5_summary.json")
    joined_csv = run_dir / "derived" / "requests_labelled.csv"

    row = {
        "run_id": run_id,
        **parsed,
        "netem_mode": meta.get("netem_mode"),
        "valid": validity.get("valid", False),
        "invalid_reasons": ",".join(validity.get("failed_codes", [])),
        "offered": None,
    }
    for c in METRIC_COLS:
        row[c] = None

    if summary:
        row["offered"] = summary.get("offered_requests")
        row["dmr"] = summary.get("DMR")
        row["offload_ratio"] = summary.get("offload_ratio")
        row["edge_ratio"] = summary.get("edge_ratio")
        eo = summary.get("execution_outcomes", {})
        offered = summary.get("offered_requests") or 1
        row["reject_ratio"] = eo.get("rejected", 0) / offered
        row["drop_ratio"] = eo.get("execution_drop", 0) / offered
        row["late_ratio"] = eo.get("late_completed", 0) / offered
        row["tar"] = summary.get("TAR")
        row["f1_completed"] = (
            summary.get("classification_on_all_completed_results", {}).get("f1")
        )
        row["f1_ontime"] = (
            summary.get("classification_on_on_time_results", {}).get("f1")
        )
        # Minor: populate mean_standardization_ms from m1
        m1 = summary.get("m1", {})
        row["mean_standardization_ms"] = m1.get("mean_standardization_ms")
        # loadavg_start from meta if present
        row["loadavg_start"] = meta.get("loadavg_start")
        tl = summary.get("total_latency_ms", {})
        row["total_p50"] = tl.get("p50")
        row["total_p95"] = tl.get("p95")
        pd_lat = summary.get("latency_statistics", {}).get("pre_decision_ms", {})
        row["predec_p50"] = pd_lat.get("p50")
        row["predec_p95"] = pd_lat.get("p95")
        do = summary.get("latency_statistics", {}).get("decision_overhead_ms", {})
        row["decision_overhead_p50"] = do.get("p50")
        rtt = summary.get("network_statistics", {}).get("workload_rtt_ms", {})
        row["rtt_p50"] = rtt.get("p50")
        row["rtt_p95"] = rtt.get("p95")
        exc = summary.get("latency_predictor_exceedance", {})
        row["exceedance_edge"] = exc.get("edge", {}).get("exceedance_rate")
        row["exceedance_cloud"] = exc.get("cloud", {}).get("exceedance_rate")

        # pcap drop from cicflowmeter log
        cfm_log = run_dir / "edge" / "cicflowmeter.log"
        if cfm_log.exists():
            content = cfm_log.read_text(errors="ignore")
            m = re.search(r"\[PCAP\]\s+stats_rc=\d+\s+recv=(\d+)\s+drop=(\d+)", content)
            if m:
                recv = int(m.group(1))
                drop = int(m.group(2))
                if recv > 0:
                    row["pcap_drop"] = drop / recv

    # Compute deadline-group DMR + peak flow rate from m5_requests
    req_csv = run_dir / "edge" / "m5" / "m5_requests.csv"
    if req_csv.exists():
        try:
            rdf = pd.read_csv(req_csv, encoding="utf-8-sig")
            if len(rdf) > 0:
                if "deadline_budget_ms" in rdf.columns and "status" in rdf.columns:
                    on_time_mask = (rdf["status"] == "on_time")
                    short_mask = rdf["deadline_budget_ms"] <= 60
                    long_mask = rdf["deadline_budget_ms"] >= 120
                    if short_mask.sum() > 0:
                        row["dmr_short"] = 1.0 - float(on_time_mask[short_mask].mean())
                    if long_mask.sum() > 0:
                        row["dmr_long"] = 1.0 - float(on_time_mask[long_mask].mean())
                if "t0_mono" in rdf.columns:
                    bins = rdf["t0_mono"].astype(int)
                    counts = bins.value_counts()
                    if len(counts) > 0:
                        row["flows_peak_per_s"] = int(counts.max())
        except Exception as e:
            print(f"[aggregate] {run_id} deadline DMR/peak calc error: {e}")

    # From joined CSV — offline metrics override summary's nulls
    if joined_csv.exists():
        try:
            jdf = pd.read_csv(joined_csv, encoding="utf-8-sig")
            if "true_label" in jdf.columns and jdf["true_label"].notna().any():
                from .join_labels import compute_offline_metrics
                om = compute_offline_metrics(jdf)
                for k in ("tar", "f1_completed", "f1_ontime",
                          "f1_effective", "recall_completed", "fpr",
                          "benign_on_time_rate"):
                    if om.get(k) is not None:
                        row[k] = om[k]
                n_labelled = om.get("n_labelled", 0)
                row["label_coverage"] = (
                    n_labelled / max(1, row["offered"]) if row["offered"] else None
                )
            # pcap drop from validity
        except Exception as e:
            print(f"[aggregate] {run_id} joined CSV error: {e}")

    return row


def aggregate_suite(suite_dir: Path) -> dict:
    runs_dir = suite_dir / "runs"
    rows = []
    for run_dir in sorted(runs_dir.iterdir()):
        if not run_dir.is_dir():
            continue
        rows.append(extract_run_row(run_dir))

    df = pd.DataFrame(rows)

    # Aggregate per cell
    if not df.empty:
        df_valid = df[df["valid"] == True]
        keys = ["tier", "dataset", "scenario", "policy", "K_slot", "netem_mode"]
        agg_dict = {"run_id": "count"}
        for c in METRIC_COLS:
            agg_dict[f"{c}_mean"] = pd.NamedAgg(column=c, aggfunc="mean")
            agg_dict[f"{c}_std"] = pd.NamedAgg(column=c, aggfunc="std")
        agg_dict["n_rep"] = pd.NamedAgg(column="run_id", aggfunc="count")
        agg_dict.pop("run_id", None)
        per_cell = df_valid.groupby(keys, dropna=False).agg(**agg_dict).reset_index()
    else:
        per_cell = pd.DataFrame()

    return {
        "results_per_run": df,
        "results_per_cell": per_cell,
    }


def paired_differences(df_per_run: pd.DataFrame) -> pd.DataFrame:
    """Pair P vs R, P vs L on same (dataset, scenario, K_slot, netem_mode, rep)."""
    if df_per_run.empty:
        return pd.DataFrame()

    rows = []
    pair_specs = [("P", "R"), ("P", "L")]

    for pol_a, pol_b in pair_specs:
        for metric in ("dmr", "offload_ratio", "f1_completed", "f1_ontime",
                       "tar", "total_p95", "predec_p95"):
            df_a = df_per_run[
                (df_per_run["policy"] == pol_a) & (df_per_run["valid"] == True)
            ][["dataset", "scenario", "K_slot", "netem_mode", "rep",
                "run_id", metric]].copy()
            df_b = df_per_run[
                (df_per_run["policy"] == pol_b) & (df_per_run["valid"] == True)
            ][["dataset", "scenario", "K_slot", "netem_mode", "rep",
                "run_id", metric]].copy()
            df_a = df_a.rename(columns={metric: f"{metric}_{pol_a}",
                                         "run_id": f"run_id_{pol_a}"})
            df_b = df_b.rename(columns={metric: f"{metric}_{pol_b}",
                                         "run_id": f"run_id_{pol_b}"})
            merged = df_a.merge(
                df_b, on=["dataset", "scenario", "K_slot", "netem_mode", "rep"],
                how="inner",
            )
            for _, r in merged.iterrows():
                va = r[f"{metric}_{pol_a}"]
                vb = r[f"{metric}_{pol_b}"]
                if pd.notna(va) and pd.notna(vb):
                    rows.append({
                        "metric": metric,
                        "pair": f"{pol_a}_minus_{pol_b}",
                        "dataset": r["dataset"],
                        "scenario": r["scenario"],
                        "K_slot": r["K_slot"],
                        "netem_mode": r["netem_mode"],
                        "rep": r["rep"],
                        "value_a": va,
                        "value_b": vb,
                        "diff": va - vb,
                    })
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser(description="Aggregate PRO-IDS test suite")
    ap.add_argument("--suite", required=True, help="Path to suite dir")
    ap.add_argument("--out-dir", default=None,
                    help="Output dir (default: <suite>/aggregate)")
    args = ap.parse_args()

    suite_dir = Path(args.suite).expanduser().resolve()
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir \
        else suite_dir / "aggregate"
    out_dir.mkdir(parents=True, exist_ok=True)

    agg = aggregate_suite(suite_dir)
    per_run = agg["results_per_run"]
    per_cell = agg["results_per_cell"]

    per_run.to_csv(out_dir / "results_per_run.csv", index=False)
    print(f"[aggregate] results_per_run.csv ({len(per_run)} rows)")

    per_cell.to_csv(out_dir / "results_per_cell.csv", index=False)
    print(f"[aggregate] results_per_cell.csv ({len(per_cell)} rows)")

    paired = paired_differences(per_run)
    paired.to_csv(out_dir / "paired_differences.csv", index=False)
    print(f"[aggregate] paired_differences.csv ({len(paired)} rows)")

    # Summary
    n_valid = int(per_run["valid"].sum()) if not per_run.empty else 0
    print(f"[aggregate] valid runs: {n_valid}/{len(per_run)}")


if __name__ == "__main__":
    main()
