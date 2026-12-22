#!/usr/bin/env python3
"""Generate Markdown tables and Matplotlib figures for PRO-IDS v1.1 suite.

Implements §11.5 and §12 of PRO-IDS Thiết kế thử nghiệm v1.1:
  Tables  -> <suite_dir>/aggregate/tables/
    - summary_main.md       : mean (CI) of DMR, TAR, offload, total_p95, predec_p95
    - summary_deadlines.md  : DMR by deadline group (short <=60ms, long >=120ms)
    - hypotheses.md         : HY1-HY4 (+ HY0 note) from analysis thresholds
  Figures -> <suite_dir>/aggregate/figures/
    - dmr_by_scenario.png   : grouped bars of DMR by policy per scenario
    - offload_by_scenario.png
    - dynamic_<SCN>.png     : windowed offload & DMR + netem delay (G3, G5, G6)
    - event_<SCN>.png       : windowed offload & DMR + fault window (H5, H6)

Usage:
  python3 analysis/report.py --suite-dir results_suite/<suite_id> \
      --config experiment.yaml
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

try:
    import yaml
except ImportError:
    yaml = None

POLICY_ORDER = ["P", "R", "L"]
POLICY_COLORS = {"P": "#2b6cb0", "R": "#c53030", "L": "#2f855a"}
DYNAMIC_SCENARIOS = ["G3", "G5", "G6"]
EVENT_SCENARIOS = ["H5", "H6"]

DEFAULT_ANALYSIS_CFG = {
    "bootstrap_B": 2000,
    "delta_min_dmr": 0.05,
    "delta_offload": 0.10,
    "delta_dmr": 0.05,
    "auroc_min": 0.7,
    "netem_skew_max_ms": 300,
}


def load_config(config_path: Path | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_ANALYSIS_CFG)
    if config_path is None or not config_path.exists() or yaml is None:
        return cfg
    with config_path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    analysis = raw.get("analysis") or {}
    gates = raw.get("gates") or {}
    for k in ("bootstrap_B", "delta_min_dmr", "delta_offload", "delta_dmr"):
        if k in analysis:
            cfg[k] = analysis[k]
    for k in ("auroc_min", "netem_skew_max_ms"):
        if k in gates:
            cfg[k] = gates[k]
    return cfg


def read_csv_safe(path: Path) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path, encoding="utf-8-sig")
    except pd.errors.EmptyDataError:
        return pd.DataFrame()


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def bootstrap_ci(
    values: np.ndarray,
    n_boot: int = 2000,
    alpha: float = 0.05,
    seed: int = 2026,
) -> tuple[float, float, float]:
    """Bootstrap percentile CI. N6: for n<5, use t-CI bounds (more honest)."""
    vals = values[~np.isnan(values)]
    if len(vals) == 0:
        return (math.nan, math.nan, math.nan)
    mean = float(np.mean(vals))
    n = len(vals)
    if n == 1:
        return (mean, mean, mean)

    # N6: t-CI for small n (df=n-1). Bootstrap underestimates at n=3.
    if n < 5:
        se = float(np.std(vals, ddof=1) / np.sqrt(n)) if n > 1 else 0.0
        try:
            from scipy.stats import t as _t
            tcrit = float(_t.ppf(1 - alpha / 2, df=n - 1))
        except ImportError:
            # fallback: df=1→12.71, 2→4.30, 3→3.18, 4→2.78
            _tbl = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78}
            tcrit = _tbl.get(n - 1, 2.0)
        return (mean, mean - tcrit * se, mean + tcrit * se)

    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(n_boot, n))
    means = vals[idx].mean(axis=1)
    lo = float(np.quantile(means, alpha / 2))
    hi = float(np.quantile(means, 1 - alpha / 2))
    return (mean, lo, hi)


def fmt_ci(mean: float, lo: float, hi: float, pct: bool = False, digits: int = 3) -> str:
    if math.isnan(mean):
        return "—"
    scale = 100.0 if pct else 1.0
    unit = "%" if pct else ""
    d = 1 if pct else digits
    if math.isnan(lo) or math.isnan(hi) or abs(hi - lo) < 1e-12:
        return f"{mean * scale:.{d}f}{unit}"
    return f"{mean * scale:.{d}f} [{lo * scale:.{d}f}, {hi * scale:.{d}f}]{unit}"


def df_to_markdown(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "_Không có dữ liệu hợp lệ._\n"
    sep = ["---"] * len(headers)
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(sep) + " |",
    ]
    for r in rows:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines) + "\n"


def filter_valid(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    if "valid" not in df.columns:
        return df.copy()
    mask = df["valid"].astype(str).str.lower().isin(["true", "1", "yes"])
    return df.loc[mask].copy()


def write_main_table(df_valid: pd.DataFrame, out_path: Path, n_boot: int) -> None:
    headers = [
        "Scenario", "Dataset", "Policy", "n_rep",
        "DMR", "TAR", "Offload", "Total p95 (ms)", "Pre-dec p95 (ms)",
    ]
    rows: list[list[str]] = []
    if not df_valid.empty:
        grp_cols = [c for c in ["scenario", "dataset", "policy"] if c in df_valid.columns]
        for keys, g in df_valid.groupby(grp_cols, sort=True):
            scn, ds, pol = keys if isinstance(keys, tuple) else (keys, "", "")
            dmr = fmt_ci(*bootstrap_ci(pd.to_numeric(g.get("dmr", pd.Series(dtype=float)), errors="coerce").to_numpy(), n_boot), pct=True)
            tar = fmt_ci(*bootstrap_ci(pd.to_numeric(g.get("tar", pd.Series(dtype=float)), errors="coerce").to_numpy(), n_boot), pct=True)
            off = fmt_ci(*bootstrap_ci(pd.to_numeric(g.get("offload_ratio", pd.Series(dtype=float)), errors="coerce").to_numpy(), n_boot), pct=True)
            tp95 = fmt_ci(*bootstrap_ci(pd.to_numeric(g.get("total_p95", pd.Series(dtype=float)), errors="coerce").to_numpy(), n_boot), digits=1)
            pp95 = fmt_ci(*bootstrap_ci(pd.to_numeric(g.get("predec_p95", pd.Series(dtype=float)), errors="coerce").to_numpy(), n_boot), digits=1)
            rows.append([str(scn), str(ds), str(pol), str(len(g)), dmr, tar, off, tp95, pp95])
    content = (
        "# Bảng tổng hợp chính (mean [CI 95%])\n\n"
        + df_to_markdown(headers, rows)
    )
    out_path.write_text(content, encoding="utf-8")


def write_deadline_table(df_valid: pd.DataFrame, out_path: Path, n_boot: int) -> None:
    headers = ["Scenario", "Dataset", "Policy", "n_rep", "DMR ngắn (<=60ms)", "DMR dài (>=120ms)"]
    rows: list[list[str]] = []
    if not df_valid.empty and {"dmr_short", "dmr_long"}.issubset(df_valid.columns):
        for (scn, ds, pol), g in df_valid.groupby(["scenario", "dataset", "policy"], sort=True):
            d_s = fmt_ci(*bootstrap_ci(pd.to_numeric(g["dmr_short"], errors="coerce").to_numpy(), n_boot), pct=True)
            d_l = fmt_ci(*bootstrap_ci(pd.to_numeric(g["dmr_long"], errors="coerce").to_numpy(), n_boot), pct=True)
            rows.append([str(scn), str(ds), str(pol), str(len(g)), d_s, d_l])
    content = (
        "# DMR theo nhóm deadline\n\n"
        + df_to_markdown(headers, rows)
    )
    out_path.write_text(content, encoding="utf-8")


def write_hypotheses_table(
    df_valid: pd.DataFrame,
    paired_df: pd.DataFrame,
    event_df: pd.DataFrame,
    dynamic_df: pd.DataFrame,
    out_path: Path,
    cfg: dict[str, Any],
) -> None:
    n_boot = int(cfg["bootstrap_B"])
    delta_min_dmr = float(cfg["delta_min_dmr"])
    rows: list[list[str]] = []

    def paired_diff_per_scenario(scns, metric, p_a, p_b):
        """B13: per-scenario paired diff; returns dict scn -> {n, mean, ci}."""
        out = {}
        if df_valid.empty or metric not in df_valid.columns:
            return out
        for scn in scns:
            sub = df_valid[df_valid["scenario"] == scn]
            if sub.empty:
                out[scn] = None; continue
            piv = sub.pivot_table(
                index=["dataset", "rep"],
                columns="policy", values=metric, aggfunc="mean",
            )
            if p_a not in piv.columns or p_b not in piv.columns:
                out[scn] = None; continue
            diff = (piv[p_a] - piv[p_b]).dropna().to_numpy(dtype=float)
            if len(diff) == 0:
                out[scn] = None; continue
            m, lo, hi = bootstrap_ci(diff, n_boot)
            out[scn] = {"n": len(diff), "mean": m, "ci": (lo, hi)}
        return out

    def paired_diff(scns: list[str], metric: str, p_a: str, p_b: str) -> tuple[float, float, float, int]:
        if df_valid.empty or metric not in df_valid.columns:
            return (math.nan, math.nan, math.nan, 0)
        sub = df_valid[df_valid["scenario"].isin(scns)]
        if sub.empty:
            return (math.nan, math.nan, math.nan, 0)
        piv = sub.pivot_table(
            index=["dataset", "scenario", "rep"],
            columns="policy",
            values=metric,
            aggfunc="mean",
        )
        if p_a not in piv.columns or p_b not in piv.columns:
            return (math.nan, math.nan, math.nan, 0)
        diff = (piv[p_a] - piv[p_b]).dropna().to_numpy(dtype=float)
        m, lo, hi = bootstrap_ci(diff, n_boot)
        return (m, lo, hi, len(diff))

    # B13: HY1 per-scenario (avoid pooling B5/C4/F3/B3 across different conditions)
    hy1_scns = ["B5", "C4", "F3", "B3"]
    per_scn = paired_diff_per_scenario(hy1_scns, "dmr", "R", "P")
    parts = []
    n_with_data = 0
    all_positive = True
    all_sig = True
    for scn in hy1_scns:
        r = per_scn.get(scn)
        if r is None:
            parts.append(f"{scn}: —"); all_positive = False; continue
        n_with_data += 1
        m, (lo, hi) = r["mean"], r["ci"]
        parts.append(f"{scn}: {m*100:.1f}% [{lo*100:.1f},{hi*100:.1f}] (n={r['n']})")
        if m < delta_min_dmr:
            all_positive = False
        if lo <= 0:
            all_sig = False
    if n_with_data == 0:
        verdict = "chưa đủ dữ liệu"
    elif all_positive and all_sig:
        verdict = "giữ nguyên (tất cả scenario dương, CI lo > 0)"
    elif all_positive:
        verdict = "hướng đúng (mean > delta_min tất cả scenario; CI có thể chứa 0 với n nhỏ)"
    else:
        verdict = "chưa nhất quán (có scenario mean < delta_min hoặc không dương)"
    rows.append(["HY1", "xác nhận", "B5, C4, F3, B3", "DMR_R − DMR_P (per-scenario)",
                 "; ".join(parts), verdict])

    # HY2: TAR_P - TAR_L >= 0 & offload_P > offload_L on A, B3, F1 (conditional on P0.7)
    m_tar, lo_tar, hi_tar, n_tar = paired_diff(["A", "B3", "F1"], "tar", "P", "L")
    m_off, lo_off, hi_off, _ = paired_diff(["A", "B3", "F1"], "offload_ratio", "P", "L")
    if n_tar == 0:
        v2 = "chưa đủ dữ liệu"
    elif lo_tar > 0:
        v2 = "giữ nguyên (xét kèm P0.7 AUROC)"
    else:
        v2 = "bác bỏ / chưa rõ (xét kèm P0.7 AUROC)"
    rows.append([
        "HY2", "xác nhận (có ĐK)", "A, B3, F1",
        f"ΔTAR / Δoffload (n={n_tar})",
        f"TAR: {fmt_ci(m_tar, lo_tar, hi_tar, pct=True)}; Off: {fmt_ci(m_off, lo_off, hi_off, pct=True)}",
        v2,
    ])

    # HY3: Spearman rho from dynamic_metrics.csv if available
    if not dynamic_df.empty and {"scenario", "policy", "spearman_rho"}.issubset(dynamic_df.columns):
        parts = []
        for scn in ("G3", "G5"):
            sub = dynamic_df[dynamic_df["scenario"] == scn]
            for pol in POLICY_ORDER:
                vals = pd.to_numeric(sub[sub["policy"] == pol]["spearman_rho"], errors="coerce").dropna()
                if not vals.empty:
                    parts.append(f"{scn}/{pol}: {vals.mean():.2f}")
        rows.append(["HY3", "xác nhận", "G3, G5", "Spearman ρ(offload, delay)", "; ".join(parts) or "—", "xem chi tiết dynamic_metrics.csv"])
    else:
        rows.append(["HY3", "xác nhận", "G3, G5", "Spearman ρ(offload, delay)", "—", "chưa có dynamic_metrics.csv"])

    # HY4: H6 offload_shift >= 0.10 for P/L, < 0.05 for R
    if not event_df.empty and {"scenario", "policy", "offload_shift"}.issubset(event_df.columns):
        h6 = event_df[event_df["scenario"] == "H6"]
        parts = []
        for pol in POLICY_ORDER:
            vals = pd.to_numeric(h6[h6["policy"] == pol]["offload_shift"], errors="coerce").dropna()
            if not vals.empty:
                parts.append(f"{pol}: {vals.mean() * 100:+.1f}%")
        rows.append(["HY4", "xác nhận", "H6", "offload(fault) − offload(pre)", "; ".join(parts) or "—", "xem chi tiết event_metrics.csv"])
    else:
        rows.append(["HY4", "xác nhận", "H6", "offload(fault) − offload(pre)", "—", "chưa có event_metrics.csv"])

    # HY0 sanity check: BEN x A and H5 edge_ratio spread < 0.05
    hy0_notes = []
    if not df_valid.empty and "edge_ratio" in df_valid.columns:
        ben_a = df_valid[(df_valid["dataset"] == "BEN") & (df_valid["scenario"] == "A")]
        if not ben_a.empty:
            means = ben_a.groupby("policy")["edge_ratio"].mean()
            spread = float(means.max() - means.min()) if len(means) > 1 else math.nan
            hy0_notes.append(f"BEN×A spread={spread * 100:.1f}%" if not math.isnan(spread) else "BEN×A: 1 policy")
        h5 = df_valid[df_valid["scenario"] == "H5"]
        if not h5.empty:
            means = h5.groupby("policy")["edge_ratio"].mean()
            spread = float(means.max() - means.min()) if len(means) > 1 else math.nan
            hy0_notes.append(f"H5 spread={spread * 100:.1f}%" if not math.isnan(spread) else "H5: 1 policy")
    rows.append(["HY0", "kiểm tra hợp lý", "BEN×A, H5", "chênh edge_ratio", "; ".join(hy0_notes) or "—", "cảnh báo nếu ≥ 5%"])

    content = (
        "# Bảng giả thuyết (HY0–HY4)\n\n"
        + df_to_markdown(["ID", "Loại", "Kịch bản", "Thống kê", "Giá trị [CI 95%]", "Kết luận"], rows)
        + "\n> Lưu ý: Không có gate fail-fast cho P vs R. Mọi kết quả đều được báo cáo kèm nhãn predictor v0.\n"
    )
    out_path.write_text(content, encoding="utf-8")


def plot_grouped_bars(
    df_valid: pd.DataFrame,
    metric: str,
    ylabel: str,
    title: str,
    out_path: Path,
    n_boot: int,
    as_pct: bool = True,
) -> bool:
    if df_valid.empty or metric not in df_valid.columns:
        return False
    scenarios = sorted(df_valid["scenario"].dropna().unique().tolist())
    policies = [p for p in POLICY_ORDER if p in df_valid["policy"].unique()]
    if not scenarios or not policies:
        return False

    x = np.arange(len(scenarios))
    width = 0.8 / len(policies)
    fig, ax = plt.subplots(figsize=(max(8, len(scenarios) * 0.9), 4.8))

    for i, pol in enumerate(policies):
        means, err_lo, err_hi = [], [], []
        for scn in scenarios:
            vals = pd.to_numeric(
                df_valid[(df_valid["scenario"] == scn) & (df_valid["policy"] == pol)][metric],
                errors="coerce",
            ).to_numpy(dtype=float)
            m, lo, hi = bootstrap_ci(vals, n_boot)
            scale = 100.0 if as_pct else 1.0
            if math.isnan(m):
                means.append(0.0)
                err_lo.append(0.0)
                err_hi.append(0.0)
            else:
                means.append(m * scale)
                err_lo.append(max(0.0, (m - lo) * scale))
                err_hi.append(max(0.0, (hi - m) * scale))
        offset = (i - (len(policies) - 1) / 2) * width
        ax.bar(
            x + offset, means, width,
            label=pol,
            color=POLICY_COLORS.get(pol, None),
            yerr=[err_lo, err_hi],
            capsize=3,
            alpha=0.9,
        )

    ax.set_xticks(x)
    ax.set_xticklabels(scenarios, rotation=30, ha="right")
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.legend(title="Policy")
    if as_pct:
        ax.set_ylim(0, 105)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return True


def plot_dynamic_scenario(
    suite_dir: Path,
    df_valid: pd.DataFrame,
    scenario: str,
    out_path: Path,
) -> bool:
    sub = df_valid[df_valid["scenario"] == scenario]
    if sub.empty:
        return False

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9.5, 6.0), sharex=True)
    has_data = False
    delay_plotted = False

    for pol in POLICY_ORDER:
        pol_runs = sub[sub["policy"] == pol]
        if pol_runs.empty:
            continue
        dfs = []
        for _, row in pol_runs.iterrows():
            run_dir = suite_dir / "runs" / str(row["run_id"])
            win_df = read_csv_safe(run_dir / "derived" / "windows.csv")
            if win_df.empty or "t_rel_s" not in win_df.columns:
                continue
            dfs.append(win_df)
            if not delay_plotted:
                tl = read_jsonl(run_dir / "netem_timeline.jsonl")
                ts, ds = [], []
                for e in tl:
                    # C2: scheduler writes t_s_relative + phase.delay_ms
                    off = e.get("t_s_relative")
                    d_ms = (e.get("phase") or {}).get("delay_ms")
                    if off is not None and d_ms is not None:
                        ts.append(float(off))
                        ds.append(float(d_ms))
                if ts:
                    ax_d = ax1.twinx()
                    ax_d.step(ts, ds, where="post", color="#4a5568", linestyle="--", alpha=0.6, label="Delay (ms)")
                    ax_d.set_ylabel("Netem delay (ms)", color="#4a5568")
                    ax_d.tick_params(axis="y", labelcolor="#4a5568")
                    delay_plotted = True
        if not dfs:
            continue
        merged = pd.concat(dfs, ignore_index=True)
        agg = merged.groupby("t_rel_s", as_index=False).mean(numeric_only=True)
        color = POLICY_COLORS.get(pol)
        if "offload_ratio" in agg.columns:
            ax1.plot(agg["t_rel_s"], agg["offload_ratio"] * 100.0, label=pol, color=color, linewidth=1.8)
            has_data = True
        if "dmr" in agg.columns:
            ax2.plot(agg["t_rel_s"], agg["dmr"] * 100.0, label=pol, color=color, linewidth=1.8)
            has_data = True

    if not has_data:
        plt.close(fig)
        return False

    ax1.set_ylabel("Offload ratio (%)")
    ax1.set_ylim(-2, 102)
    ax1.grid(True, linestyle="--", alpha=0.35)
    ax1.legend(loc="upper left", title="Policy")
    ax1.set_title(f"Kịch bản động {scenario} — Offload & DMR theo cửa sổ")

    ax2.set_ylabel("DMR (%)")
    ax2.set_xlabel("Thời gian từ anchor (s)")
    ax2.set_ylim(-2, 102)
    ax2.grid(True, linestyle="--", alpha=0.35)
    ax2.legend(loc="upper left", title="Policy")

    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return True


def plot_event_scenario(
    suite_dir: Path,
    df_valid: pd.DataFrame,
    scenario: str,
    out_path: Path,
) -> bool:
    sub = df_valid[df_valid["scenario"] == scenario]
    if sub.empty:
        return False

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9.5, 6.0), sharex=True)
    has_data = False
    fault_shaded = False

    for pol in POLICY_ORDER:
        pol_runs = sub[sub["policy"] == pol]
        if pol_runs.empty:
            continue
        dfs = []
        for _, row in pol_runs.iterrows():
            run_dir = suite_dir / "runs" / str(row["run_id"])
            win_df = read_csv_safe(run_dir / "derived" / "windows.csv")
            if win_df.empty or "t_rel_s" not in win_df.columns:
                continue
            dfs.append(win_df)
            if not fault_shaded:
                ft = read_jsonl(run_dir / "fault_timeline.jsonl")
                t_start, t_end = None, None
                for e in ft:
                    # C2: scheduler writes fault_activate/fault_deactivate + t_s_relative
                    ev = str(e.get("event", "")).lower()
                    off = e.get("t_s_relative")
                    if off is None:
                        continue
                    if "activate" in ev and "deactivate" not in ev:
                        t_start = float(off)
                    elif "deactivate" in ev:
                        t_end = float(off)
                if t_start is not None and t_end is not None and t_end > t_start:
                    ax1.axvspan(t_start, t_end, color="#fed7d7", alpha=0.5, label="Fault window")
                    ax2.axvspan(t_start, t_end, color="#fed7d7", alpha=0.5, label="Fault window")
                    fault_shaded = True
        if not dfs:
            continue
        merged = pd.concat(dfs, ignore_index=True)
        agg = merged.groupby("t_rel_s", as_index=False).mean(numeric_only=True)
        color = POLICY_COLORS.get(pol)
        if "offload_ratio" in agg.columns:
            ax1.plot(agg["t_rel_s"], agg["offload_ratio"] * 100.0, label=pol, color=color, linewidth=1.8)
            has_data = True
        if "dmr" in agg.columns:
            ax2.plot(agg["t_rel_s"], agg["dmr"] * 100.0, label=pol, color=color, linewidth=1.8)
            has_data = True

    if not has_data:
        plt.close(fig)
        return False

    ax1.set_ylabel("Offload ratio (%)")
    ax1.set_ylim(-2, 102)
    ax1.grid(True, linestyle="--", alpha=0.35)
    ax1.legend(loc="upper left")
    ax1.set_title(f"Sự kiện lỗi {scenario} — Offload & DMR theo cửa sổ")

    ax2.set_ylabel("DMR (%)")
    ax2.set_xlabel("Thời gian từ anchor (s)")
    ax2.set_ylim(-2, 102)
    ax2.grid(True, linestyle="--", alpha=0.35)
    ax2.legend(loc="upper left")

    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return True


def generate_report(suite_dir: Path, config_path: Path | None = None) -> dict[str, list[str]]:
    agg_dir = suite_dir / "aggregate"
    tables_dir = agg_dir / "tables"
    figs_dir = agg_dir / "figures"
    tables_dir.mkdir(parents=True, exist_ok=True)
    figs_dir.mkdir(parents=True, exist_ok=True)

    cfg = load_config(config_path or (suite_dir / "experiment.yaml"))
    n_boot = int(cfg["bootstrap_B"])

    per_run = read_csv_safe(agg_dir / "results_per_run.csv")
    paired = read_csv_safe(agg_dir / "paired_differences.csv")
    dynamic = read_csv_safe(agg_dir / "dynamic_metrics.csv")
    events = read_csv_safe(agg_dir / "event_metrics.csv")
    valid = filter_valid(per_run)

    created_tables: list[str] = []
    created_figs: list[str] = []

    t_main = tables_dir / "summary_main.md"
    write_main_table(valid, t_main, n_boot)
    created_tables.append(str(t_main))

    t_dl = tables_dir / "summary_deadlines.md"
    write_deadline_table(valid, t_dl, n_boot)
    created_tables.append(str(t_dl))

    t_hy = tables_dir / "hypotheses.md"
    write_hypotheses_table(valid, paired, events, dynamic, t_hy, cfg)
    created_tables.append(str(t_hy))

    f_dmr = figs_dir / "dmr_by_scenario.png"
    if plot_grouped_bars(valid, "dmr", "DMR (%)", "DMR theo kịch bản và policy (CI 95%)", f_dmr, n_boot, as_pct=True):
        created_figs.append(str(f_dmr))

    f_off = figs_dir / "offload_by_scenario.png"
    if plot_grouped_bars(valid, "offload_ratio", "Offload ratio (%)", "Tỉ lệ offload theo kịch bản và policy (CI 95%)", f_off, n_boot, as_pct=True):
        created_figs.append(str(f_off))

    for scn in DYNAMIC_SCENARIOS:
        f_dyn = figs_dir / f"dynamic_{scn}.png"
        if plot_dynamic_scenario(suite_dir, valid, scn, f_dyn):
            created_figs.append(str(f_dyn))

    for scn in EVENT_SCENARIOS:
        f_ev = figs_dir / f"event_{scn}.png"
        if plot_event_scenario(suite_dir, valid, scn, f_ev):
            created_figs.append(str(f_ev))

    return {"tables": created_tables, "figures": created_figs}


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate PRO-IDS v1.1 Markdown tables and Matplotlib figures.")
    parser.add_argument("--suite-dir", type=Path, required=True, help="Path to results_suite/<suite_id>")
    parser.add_argument("--config", type=Path, default=None, help="Path to experiment.yaml (optional)")
    args = parser.parse_args()

    out = generate_report(args.suite_dir, args.config)
    print(f"[report] tables ({len(out['tables'])}):")
    for p in out["tables"]:
        print(f"  - {p}")
    print(f"[report] figures ({len(out['figures'])}):")
    for p in out["figures"]:
        print(f"  - {p}")


if __name__ == "__main__":
    main()
