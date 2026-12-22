#!/usr/bin/env python3
"""H5/H6 event metrics (design v1.1 §11.4).

Computes detection_time, cloud_routes_during_fault, offload_shift,
recovery_time, DMR_pre/fault/post from per-run files.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

EVENT_SCENARIOS = ("H5", "H6")


def _load_jsonl(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for line in path.read_text(errors="ignore").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _find_fault_window(fault_timeline: list[dict]) -> tuple[float | None, float | None]:
    t_act = t_deact = None
    for e in fault_timeline:
        ev = str(e.get("event", "")).lower()
        if "activate" in ev and "deactivate" not in ev:
            r = e.get("result") or {}
            t_act = r.get("t_mono_before") or r.get("t_mono_after")
        elif "deactivate" in ev:
            r = e.get("result") or {}
            t_deact = r.get("t_mono_before") or r.get("t_mono_after")
    return t_act, t_deact


def _dmr(sub: pd.DataFrame) -> float | None:
    if len(sub) == 0:
        return None
    return float((sub["status"] != "on_time").mean())


def _offload(sub: pd.DataFrame) -> float | None:
    if len(sub) == 0:
        return None
    return float((sub["route"] == "cloud").mean())


def _detection_time_h5(m2_log: Path, t_activate: float) -> float | None:
    """Seconds from t_activate to first m2 sample with cloud_service_ok=False."""
    if not m2_log.exists() or t_activate is None:
        return None
    for rec in _load_jsonl(m2_log):
        ts = rec.get("timestamp_mono")
        if ts is None or ts < t_activate:
            continue
        if rec.get("cloud_service_ok") is False:
            return float(ts - t_activate)
    return None


def _recovery_time(df: pd.DataFrame, t_deactivate: float,
                    dmr_pre: float | None, delta: float = 0.05,
                    window_s: float = 15.0, hop_s: float = 5.0,
                    min_n: int = 10, confirm_windows: int = 3) -> float | None:
    """Seconds from t_deactivate until rolling DMR within delta for confirm_windows."""
    if dmr_pre is None or t_deactivate is None:
        return None
    post = df[df["t0_mono"] >= t_deactivate].sort_values("t0_mono")
    if len(post) < min_n:
        return None
    t_end = float(post["t0_mono"].max())
    t_cur = t_deactivate
    streak = 0
    while t_cur < t_end:
        w = post[(post["t0_mono"] >= t_cur) & (post["t0_mono"] < t_cur + window_s)]
        if len(w) >= min_n:
            d = _dmr(w)
            if d is not None and abs(d - dmr_pre) <= delta:
                streak += 1
                if streak >= confirm_windows:
                    return float(t_cur + window_s - t_deactivate)
            else:
                streak = 0
        else:
            streak = 0
        t_cur += hop_s
    return None


def compute_event_metrics(run_dir: Path) -> dict | None:
    """Compute H5/H6 metrics for one run. Returns dict or None if not event."""
    meta_path = run_dir / "meta.json"
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text())
    except json.JSONDecodeError:
        return None
    scenario = meta.get("scenario")
    if scenario not in EVENT_SCENARIOS:
        return None

    fault_tl = _load_jsonl(run_dir / "fault_timeline.jsonl")
    t_act, t_deact = _find_fault_window(fault_tl)

    req_csv = run_dir / "derived" / "requests_labelled.csv"
    if not req_csv.exists():
        req_csv = run_dir / "edge" / "m5" / "m5_requests.csv"
    df = pd.read_csv(req_csv, encoding="utf-8-sig") if req_csv.exists() else pd.DataFrame()

    dmr_pre = dmr_fault = dmr_post = None
    offload_pre = offload_fault = offload_post = None
    cloud_routes_during = None

    if len(df) > 0 and t_act is not None and t_deact is not None:
        pre = df[df["t0_mono"] < t_act]
        fault = df[(df["t0_mono"] >= t_act) & (df["t0_mono"] < t_deact)]
        post = df[df["t0_mono"] >= t_deact]
        dmr_pre = _dmr(pre); dmr_fault = _dmr(fault); dmr_post = _dmr(post)
        offload_pre = _offload(pre); offload_fault = _offload(fault); offload_post = _offload(post)
        cloud_routes_during = int((fault["route"] == "cloud").sum())

    detection_time = None
    if scenario == "H5" and t_act is not None:
        m2_log = run_dir / "edge" / "m5" / "m2" / "m2_monitoring.jsonl"
        detection_time = _detection_time_h5(m2_log, t_act)

    recovery_time = _recovery_time(df, t_deact, dmr_pre) if t_deact is not None else None

    offload_shift = None
    if offload_fault is not None and offload_pre is not None:
        offload_shift = offload_fault - offload_pre

    return {
        "run_id": run_dir.name,
        "dataset": meta.get("dataset"),
        "scenario": scenario,
        "policy": meta.get("policy"),
        "rep": meta.get("rep"),
        "n_requests": int(len(df)),
        "t_activate": t_act,
        "t_deactivate": t_deact,
        "dmr_pre": dmr_pre,
        "dmr_fault": dmr_fault,
        "dmr_post": dmr_post,
        "offload_pre": offload_pre,
        "offload_fault": offload_fault,
        "offload_post": offload_post,
        "offload_shift": offload_shift,
        "detection_time": detection_time,
        "recovery_time": recovery_time,
        "cloud_routes_during_fault": cloud_routes_during,
    }


def main():
    ap = argparse.ArgumentParser(description="Compute H5/H6 event metrics")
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
            try:
                r = compute_event_metrics(run_dir)
            except Exception as e:
                print(f"[events] {run_dir.name} error: {e}")
                continue
            if r is not None:
                rows.append(r)
                print(f"[events] {run_dir.name}  offload_shift={r.get('offload_shift')}")

    out_path = Path(args.out) if args.out else suite_dir / "aggregate" / "event_metrics.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(out_path, index=False)
    print(f"[events] wrote {out_path} ({len(rows)} runs)")


if __name__ == "__main__":
    main()
