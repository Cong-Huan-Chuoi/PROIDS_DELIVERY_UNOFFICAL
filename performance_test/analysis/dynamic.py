#!/usr/bin/env python3
"""Adaptation time & G6 metrics (design v1.1 §11.3)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


def load_timeline(path: Path) -> list[dict]:
    records = []
    if not path.exists():
        return records
    with path.open("r", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def find_transitions(timeline: list[dict]) -> list[dict]:
    """Return netem_change events (exclude anchor_set, fault events)."""
    return [e for e in timeline if e.get("event") == "netem_change"]


def compute_adaptation_time(
    df_requests: pd.DataFrame,
    transition_t_mono: float,
    metric: str = "dmr",
    window_s: float = 15.0,
    hop_s: float = 5.0,
    min_n: int = 10,
    ref_window_s: float = 20.0,
    confirm_windows: int = 3,
    delta: float = 0.05,
    skew_ms: float = 300.0,
) -> dict:
    """Compute adaptation time per §11.3.

    Returns dict with adaptation_time_s, m_ref, peak_dmr_30s, area.
    """
    skew_s = skew_ms / 1000.0
    df = df_requests.copy()

    # Filter to window around transition
    start = transition_t_mono - window_s - skew_s
    df = df[df["t0_mono"] >= start]

    if len(df) < min_n:
        return {"adaptation_time_s": None, "reason": "too_few_requests"}

    # Metric
    if metric == "dmr":
        df["_metric"] = (df["status"] != "on_time").astype(float)
    elif metric == "offload_ratio":
        df["_metric"] = (df["route"] == "cloud").astype(float)
    else:
        return {"adaptation_time_s": None, "reason": f"unknown_metric:{metric}"}

    # Exclude requests within ±skew
    df = df[
        (df["t0_mono"] < transition_t_mono - skew_s) |
        (df["t0_mono"] > transition_t_mono + skew_s)
    ]
    if len(df) < min_n:
        return {"adaptation_time_s": None, "reason": "too_few_after_skew"}

    # Reference value = mean over last ref_window_s of run
    t_end = df["t0_mono"].max()
    ref = df[df["t0_mono"] >= t_end - ref_window_s]
    if len(ref) < min_n:
        return {"adaptation_time_s": None, "reason": "too_few_in_ref"}

    m_ref = float(ref["_metric"].mean())

    # Rolling windows
    windows = []
    t = transition_t_mono + window_s
    while t <= t_end:
        w = df[(df["t0_mono"] >= t - window_s) & (df["t0_mono"] <= t)]
        if len(w) >= min_n:
            windows.append({"t_end": t, "mean": float(w["_metric"].mean()), "n": len(w)})
        else:
            windows.append({"t_end": t, "mean": np.nan, "n": len(w)})
        t += hop_s

    if not windows:
        return {"adaptation_time_s": None, "reason": "no_windows"}

    # Find first confirm_windows consecutive windows within delta of m_ref
    adapt_time = None
    for i in range(len(windows) - confirm_windows + 1):
        seq = windows[i:i + confirm_windows]
        if all(
            not np.isnan(w["mean"]) and abs(w["mean"] - m_ref) <= delta
            for w in seq
        ):
            adapt_time = float(seq[0]["t_end"] - transition_t_mono)
            break

    # Peak DMR in 30s after transition (5s rolling max)
    peak_dmr = None
    peak_df = df[
        (df["t0_mono"] >= transition_t_mono) &
        (df["t0_mono"] <= transition_t_mono + 30)
    ].sort_values("t0_mono")
    if len(peak_df) >= 5 and metric == "dmr":
        peak_series = peak_df["_metric"].rolling(window=min(20, len(peak_df)),
                                                  min_periods=1).mean()
        peak_dmr = float(peak_series.max())

    # Area ∫ max(0, DMR(t) - DMR_ref) dt
    area = None
    post = df[df["t0_mono"] > transition_t_mono].sort_values("t0_mono")
    if len(post) > 1:
        excess = np.maximum(0.0, post["_metric"].values - m_ref)
        t_values = post["t0_mono"].values
        dt = np.diff(t_values, prepend=t_values[0])
        area = float(np.sum(excess * dt))

    return {
        "adaptation_time_s": adapt_time,
        "m_ref": m_ref,
        "peak_dmr_30s": peak_dmr,
        "area": area,
        "n_windows": len(windows),
    }


def g6_metrics(df_requests: pd.DataFrame, timeline: list[dict],
               hysteresis: float = 0.10, window_s: float = 15.0,
               hop_s: float = 5.0, min_n: int = 10) -> dict:
    """G6 oscillation: flip rate, DMR variance."""
    df = df_requests.copy()
    df["_offload"] = (df["route"] == "cloud").astype(float)
    df["_dmr"] = (df["status"] != "on_time").astype(float)

    t_end = df["t0_mono"].max()
    t_start = df["t0_mono"].min()
    windows = []
    t = t_start + window_s
    while t <= t_end:
        w = df[(df["t0_mono"] >= t - window_s) & (df["t0_mono"] <= t)]
        if len(w) >= min_n:
            windows.append({
                "t_end": t,
                "offload": float(w["_offload"].mean()),
                "dmr": float(w["_dmr"].mean()),
            })
        t += hop_s

    if len(windows) < 2:
        return {"flip_rate_per_min": None, "dmr_variance": None,
                "offload_variance": None}

    offload_series = [w["offload"] for w in windows]
    dmr_series = [w["dmr"] for w in windows]

    median_o = float(np.median(offload_series))
    high_thresh = median_o + hysteresis / 2
    low_thresh = median_o - hysteresis / 2

    # Hysteresis: count state changes
    state = None
    n_flips = 0
    for o in offload_series:
        if state is None:
            state = "high" if o > high_thresh else ("low" if o < low_thresh else "mid")
        elif state != "high" and o > high_thresh:
            if state != "mid" and state != "init":
                n_flips += 1
            state = "high"
        elif state != "low" and o < low_thresh:
            if state != "mid" and state != "init":
                n_flips += 1
            state = "low"

    total_minutes = (t_end - t_start) / 60.0
    flip_rate = n_flips / total_minutes if total_minutes > 0 else None

    return {
        "flip_rate_per_min": flip_rate,
        "dmr_variance": float(np.var(dmr_series)),
        "offload_variance": float(np.var(offload_series)),
        "n_windows": len(windows),
    }


def analyze_run_dynamic(run_dir: Path) -> dict:
    """Analyze one run's dynamic metrics."""
    timeline_path = run_dir / "netem_timeline.jsonl"
    joined_csv = run_dir / "derived" / "requests_labelled.csv"
    requests_csv = run_dir / "edge" / "m5" / "m5_requests.csv"

    csv_path = joined_csv if joined_csv.exists() else requests_csv
    if not csv_path.exists():
        return {"error": "no requests CSV"}

    df = pd.read_csv(csv_path, encoding="utf-8-sig")
    if df.empty:
        return {"error": "empty requests CSV"}

    timeline = load_timeline(timeline_path)
    transitions = find_transitions(timeline)

    result = {
        "run_id": run_dir.name,
        "n_transitions": len(transitions),
        "transitions": [],
    }

    # Per transition
    for tr in transitions:
        # Find t_mono of this transition from records (edge side)
        edge_recs = tr.get("records", {}).get("edge", [])
        if not edge_recs:
            continue
        t_mono = edge_recs[0].get("t_mono_before")
        if t_mono is None:
            continue

        adapt_dmr = compute_adaptation_time(df, t_mono, metric="dmr")
        adapt_offload = compute_adaptation_time(df, t_mono, metric="offload_ratio")

        result["transitions"].append({
            "t_s_relative": tr.get("t_s_relative"),
            "t_mono": t_mono,
            "dmr": adapt_dmr,
            "offload_ratio": adapt_offload,
        })

    # G6 metrics if many transitions (>=4)
    if len(transitions) >= 4:
        result["g6"] = g6_metrics(df, timeline)

    return result


def main():
    ap = argparse.ArgumentParser(description="Compute dynamic metrics")
    ap.add_argument("--suite", required=True)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    suite_dir = Path(args.suite).expanduser().resolve()
    runs_dir = suite_dir / "runs"

    results = []
    for run_dir in sorted(runs_dir.iterdir()):
        if not run_dir.is_dir():
            continue
        meta = {}
        meta_path = run_dir / "meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
        scenario = meta.get("scenario")
        if scenario not in ("G3", "G5", "G6"):
            continue
        print(f"[dynamic] {run_dir.name}")
        try:
            result = analyze_run_dynamic(run_dir)
            results.append(result)
        except Exception as e:
            print(f"  ERROR: {e}")

    out_path = Path(args.out) if args.out else suite_dir / "aggregate" / "dynamic_metrics.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2))
    print(f"[dynamic] wrote {out_path} ({len(results)} runs)")


if __name__ == "__main__":
    main()
