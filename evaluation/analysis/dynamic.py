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
    next_transition_t_mono: float | None = None,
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

    # B5: ref = last ref_window_s of phase (up to next transition, or end of run)
    t_end = df["t0_mono"].max()
    phase_end = next_transition_t_mono if next_transition_t_mono is not None else t_end
    ref = df[(df["t0_mono"] >= phase_end - ref_window_s) &
             (df["t0_mono"] <= phase_end)]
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
            # B5: τ = start of first window (design §11.3)
            adapt_time = float(seq[0]["t_end"] - window_s - transition_t_mono)
            break

    # B5: time-based peak DMR in 30s after transition (5s windows)
    peak_dmr = None
    if metric == "dmr":
        t_cur = transition_t_mono
        best = None
        while t_cur <= transition_t_mono + 30:
            w = df[(df["t0_mono"] >= t_cur) & (df["t0_mono"] < t_cur + 5.0)]
            if len(w) >= 3:
                val = float(w["_metric"].mean())
                best = val if best is None else max(best, val)
            t_cur += 1.0
        peak_dmr = best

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


def compute_spearman_rho(run_dir: Path) -> float | None:
    """Spearman correlation: phase delay vs offload_ratio (HY3)."""
    timeline = load_timeline(run_dir / "netem_timeline.jsonl")
    anchor = None
    for e in timeline:
        if e.get("event") == "anchor_set":
            anchor = e.get("anchor_mono")
            break
    if anchor is None:
        return None

    req_csv = run_dir / "derived" / "requests_labelled.csv"
    if not req_csv.exists():
        req_csv = run_dir / "edge" / "m5" / "m5_requests.csv"
    if not req_csv.exists():
        return None
    df = pd.read_csv(req_csv, encoding="utf-8-sig")
    if df.empty:
        return None

    initial_delay = 0.0
    p0_path = run_dir / "netem_apply_phase0.json"
    if p0_path.exists():
        try:
            p0 = json.loads(p0_path.read_text())
            initial_delay = float((p0.get("phase") or {}).get("delay_ms") or 0.0)
        except Exception:
            pass

    changes = [e for e in timeline if e.get("event") == "netem_change"]
    phase_starts = [anchor]
    phase_delays = [initial_delay]
    for ch in changes:
        recs = (ch.get("records") or {}).get("edge", [])
        if recs and recs[0].get("t_mono_before") is not None:
            phase_starts.append(recs[0]["t_mono_before"])
            d = (ch.get("phase") or {}).get("delay_ms")
            phase_delays.append(float(d) if d is not None else 0.0)

    if len(phase_starts) < 3:
        return None

    delays_arr = []
    offloads_arr = []
    for i in range(len(phase_starts)):
        t0 = phase_starts[i]
        t1 = phase_starts[i + 1] if i + 1 < len(phase_starts) else float("inf")
        w = df[(df["t0_mono"] >= t0) & (df["t0_mono"] < t1)]
        if len(w) >= 10:
            delays_arr.append(phase_delays[i])
            offloads_arr.append(float((w["route"] == "cloud").mean()))

    if len(delays_arr) < 3:
        return None

    try:
        from scipy.stats import spearmanr
        rho, _ = spearmanr(delays_arr, offloads_arr)
        return float(rho) if not (rho is None or np.isnan(rho)) else None
    except ImportError:
        def _rank(arr):
            order = np.argsort(np.argsort(arr)) + 1
            return order.astype(float)
        rx, ry = _rank(np.array(delays_arr)), _rank(np.array(offloads_arr))
        n = len(delays_arr)
        d2 = np.sum((rx - ry) ** 2)
        denom = n * (n * n - 1)
        return float(1 - 6 * d2 / denom) if denom > 0 else None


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
    for i, tr in enumerate(transitions):
        edge_recs = tr.get("records", {}).get("edge", [])
        if not edge_recs:
            continue
        t_mono = edge_recs[0].get("t_mono_before")
        if t_mono is None:
            continue

        # B5: find next transition time (bounds the phase for m_ref)
        next_t = None
        for j in range(i + 1, len(transitions)):
            next_recs = transitions[j].get("records", {}).get("edge", [])
            if next_recs:
                next_t = next_recs[0].get("t_mono_before")
                break

        adapt_dmr = compute_adaptation_time(
            df, t_mono, next_transition_t_mono=next_t, metric="dmr")
        adapt_offload = compute_adaptation_time(
            df, t_mono, next_transition_t_mono=next_t, metric="offload_ratio")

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
    ap = argparse.ArgumentParser(description="Compute dynamic metrics (flat CSV)")
    ap.add_argument("--suite", required=True)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    suite_dir = Path(args.suite).expanduser().resolve()
    runs_dir = suite_dir / "runs"
    rows = []
    if runs_dir.exists():
        for run_dir in sorted(runs_dir.iterdir()):
            if not run_dir.is_dir():
                continue
            meta_path = run_dir / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text())
            except json.JSONDecodeError:
                continue
            scenario = meta.get("scenario")
            if scenario not in ("G3", "G5", "G6"):
                continue
            print(f"[dynamic] {run_dir.name}")
            try:
                result = analyze_run_dynamic(run_dir)
            except Exception as e:
                print(f"  ERROR: {e}")
                continue

            row = {
                "run_id": run_dir.name,
                "dataset": meta.get("dataset"),
                "scenario": scenario,
                "policy": meta.get("policy"),
                "rep": meta.get("rep"),
                "n_transitions": result.get("n_transitions", 0),
                "adaptation_time_s": None,
                "m_ref": None,
                "peak_dmr_30s": None,
                "spearman_rho": None,
                "flip_rate_per_min": None,
                "dmr_variance": None,
                "offload_variance": None,
            }
            trans = result.get("transitions", [])
            adapt_vals = [t["dmr"].get("adaptation_time_s") for t in trans
                          if t.get("dmr", {}).get("adaptation_time_s") is not None]
            mref_vals = [t["dmr"].get("m_ref") for t in trans
                         if t.get("dmr", {}).get("m_ref") is not None]
            peak_vals = [t["dmr"].get("peak_dmr_30s") for t in trans
                         if t.get("dmr", {}).get("peak_dmr_30s") is not None]
            if adapt_vals:
                row["adaptation_time_s"] = float(np.mean(adapt_vals))
            if mref_vals:
                row["m_ref"] = float(np.mean(mref_vals))
            if peak_vals:
                row["peak_dmr_30s"] = float(np.mean(peak_vals))

            if scenario == "G6" and "g6" in result:
                g6 = result["g6"]
                row["flip_rate_per_min"] = g6.get("flip_rate_per_min")
                row["dmr_variance"] = g6.get("dmr_variance")
                row["offload_variance"] = g6.get("offload_variance")

            if scenario in ("G3", "G5"):
                try:
                    row["spearman_rho"] = compute_spearman_rho(run_dir)
                except Exception as e:
                    print(f"  spearman error: {e}")

            rows.append(row)

    out_path = Path(args.out) if args.out else suite_dir / "aggregate" / "dynamic_metrics.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(out_path, index=False)
    print(f"[dynamic] wrote {out_path} ({len(rows)} runs)")


if __name__ == "__main__":
    main()
