"""Rolling window metrics for dynamic/event analysis (design v1.1 §11.3)."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


def _find_anchor(timeline_jsonl: Path | None, fallback: float | None,
                  df: pd.DataFrame) -> tuple[float, str]:
    """Priority: anchor_set event > fallback > min(t0_mono)."""
    if timeline_jsonl and timeline_jsonl.exists():
        try:
            for line in timeline_jsonl.read_text(errors="ignore").splitlines():
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get("event") == "anchor_set" and e.get("anchor_mono") is not None:
                    return float(e["anchor_mono"]), "anchor_set"
        except OSError:
            pass
    if fallback is not None:
        return float(fallback), "meta.t_replay_start_mono"
    return float(df["t0_mono"].min()), "min_t0_mono"


def generate_windows_csv(
    requests_csv: Path,
    timeline_jsonl: Path | None,
    out_csv: Path,
    anchor_mono: float | None = None,
    window_s: float = 15.0,
    hop_s: float = 5.0,
    min_n: int = 10,
) -> dict:
    """Build rolling window metrics (t_rel_s, offload_ratio, dmr, n).

    Anchor priority: (1) anchor_set in timeline, (2) anchor_mono arg,
    (3) min(t0_mono) fallback.
    """
    requests_csv = Path(requests_csv)
    if not requests_csv.exists():
        return {"ok": False, "error": "requests_csv not found"}
    df = pd.read_csv(requests_csv, encoding="utf-8-sig")
    if df.empty or "t0_mono" not in df.columns:
        return {"ok": False, "error": "empty or missing t0_mono"}

    anchor, anchor_src = _find_anchor(timeline_jsonl, anchor_mono, df)
    df["t_rel_s"] = df["t0_mono"] - anchor
    df["_dmr"] = (df["status"] != "on_time").astype(float)
    df["_offload"] = (df["route"] == "cloud").astype(float)

    t_min = float(df["t_rel_s"].min())
    t_max = float(df["t_rel_s"].max())
    if t_max < window_s:
        return {"ok": False, "error": f"run too short: {t_max:.1f}s < window {window_s}s"}

    rows = []
    t = t_min
    while t <= t_max:
        w = df[(df["t_rel_s"] >= t) & (df["t_rel_s"] < t + window_s)]
        if len(w) >= min_n:
            rows.append({
                "t_rel_s": t + window_s / 2.0,
                "offload_ratio": float(w["_offload"].mean()),
                "dmr": float(w["_dmr"].mean()),
                "n": int(len(w)),
            })
        t += hop_s

    if not rows:
        return {"ok": False, "error": f"no windows with n>={min_n}"}

    out_csv = Path(out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(out_csv, index=False)
    return {
        "ok": True,
        "n_windows": len(rows),
        "n_requests": int(len(df)),
        "anchor_mono": anchor,
        "anchor_source": anchor_src,
        "t_range_s": [t_min, t_max],
    }
