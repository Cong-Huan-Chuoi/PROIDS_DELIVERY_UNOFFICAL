#!/usr/bin/env python3
"""Join NDJSON + m5_requests.csv + labels (design v1.1 §5.3, §11).

Key: request_id numeric suffix ↔ NDJSON line index (0-based).
Apply label_mode: file | attacker_ip | table.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pandas as pd


REQUEST_ID_RE = re.compile(r"_req_(\d+)$")

# Possible IP field names in CICFlowMeter NDJSON
# B6: add common CICFlowMeter variants
SRC_IP_KEYS = ("src_ip", "source_ip", "Source IP", "Src IP", "srcip",
               "SrcAddr", "src_addr", "Source")
DST_IP_KEYS = ("dst_ip", "destination_ip", "Destination IP", "Dst IP", "dstip",
               "DstAddr", "dst_addr", "Destination")


def load_ndjson(path: Path) -> list[dict]:
    records = []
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


def extract_request_index(request_id: str) -> int | None:
    m = REQUEST_ID_RE.search(str(request_id))
    return int(m.group(1)) if m else None


def _get_field(rec: dict, keys: tuple) -> str | None:
    for k in keys:
        if k in rec and rec[k] is not None:
            return str(rec[k])
    return None


def label_by_ip(rec: dict, attacker_ips: set[str]) -> int | None:
    src = _get_field(rec, SRC_IP_KEYS)
    dst = _get_field(rec, DST_IP_KEYS)
    # B6: return None if no IP fields (avoid falsely labeling as benign)
    if src is None and dst is None:
        return None
    if (src and src in attacker_ips) or (dst and dst in attacker_ips):
        return 1
    return 0


def label_by_file(slice_label: str) -> int | None:
    if slice_label == "benign":
        return 0
    if slice_label == "attack":
        return 1
    return None


def load_table(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, encoding="utf-8-sig")


def _table_lookup(rec: dict, table_df: pd.DataFrame) -> int | None:
    """Lookup label from table CSV. Requires columns:
    src_ip, dst_ip, src_port, dst_port, proto (or similar), label.
    Returns 1/0, or None if not found.
    """
    src = _get_field(rec, SRC_IP_KEYS)
    dst = _get_field(rec, DST_IP_KEYS)
    if not src or not dst:
        return None
    candidates = table_df[
        (table_df.get("src_ip") == src) & (table_df.get("dst_ip") == dst)
    ]
    if len(candidates) == 0:
        return None
    lbl = candidates.iloc[0].get("label")
    if lbl is None:
        return None
    return 1 if int(lbl) > 0 else 0


def join_labels(
    ndjson_path: Path,
    requests_csv: Path,
    label_mode: str,
    slice_label: str | None = None,
    attacker_ips: set[str] | None = None,
    table_path: Path | None = None,
) -> dict:
    ndjson_records = load_ndjson(ndjson_path)
    df = pd.read_csv(requests_csv, encoding="utf-8-sig")

    if len(df) == 0:
        return {
            "df": df, "label_coverage": 0.0,
            "n_ndjson": len(ndjson_records), "n_requests": 0, "n_matched": 0,
        }

    df["_req_idx"] = df["request_id"].apply(extract_request_index)
    df_valid = df[df["_req_idx"].notna()].copy()

    table_df = load_table(table_path) if (label_mode == "table" and table_path) else None

    labels = []
    for _, row in df_valid.iterrows():
        idx = int(row["_req_idx"])
        if idx < 0 or idx >= len(ndjson_records):
            labels.append(None)
            continue
        rec = ndjson_records[idx]

        if label_mode == "file":
            lbl = label_by_file(slice_label) if slice_label else None
        elif label_mode == "attacker_ip":
            lbl = label_by_ip(rec, attacker_ips) if attacker_ips else None
        elif label_mode == "table":
            lbl = _table_lookup(rec, table_df) if table_df is not None else None
        else:
            lbl = None
        labels.append(lbl)

    df_valid["true_label"] = labels
    n_requests = len(df)
    n_matched = int(df_valid["true_label"].notna().sum())
    label_coverage = n_matched / max(1, n_requests)

    return {
        "df": df_valid,
        "label_coverage": label_coverage,
        "n_ndjson": len(ndjson_records),
        "n_requests": n_requests,
        "n_matched": n_matched,
    }


def compute_offline_metrics(df: pd.DataFrame) -> dict:
    """Compute TAR, F1_completed, F1_ontime, F1_effective, recall_completed, FPR.

    Assumes df has: status, route, prediction, true_label.
    prediction may be 0/1 or string ('attack'/'benign'); normalized here.
    """
    if "true_label" not in df.columns or df["true_label"].isna().all():
        return {
            "tar": None, "f1_completed": None, "f1_ontime": None,
            "f1_effective": None, "recall_completed": None, "fpr": None,
            "benign_on_time_rate": None, "n_labelled": 0,
        }

    # Normalize prediction to 0/1
    def _pred_norm(v):
        if pd.isna(v):
            return None
        if isinstance(v, (int, float)):
            return int(v) if v in (0, 1) else (1 if v > 0 else 0)
        s = str(v).strip().lower()
        if s in ("attack", "1", "true", "malicious"):
            return 1
        if s in ("benign", "0", "false", "normal"):
            return 0
        return None

    df = df.copy()
    df["_pred"] = df["prediction"].apply(_pred_norm)
    df["_label"] = df["true_label"]
    # A3 fix: keep all labelled rows (including reject/drop with no prediction).
    # TAR/F1_effective/benign_on_time_rate must count misses in denominator.
    labelled = df[df["_label"].notna()].copy()
    if len(labelled) == 0:
        return {
            "tar": None, "f1_completed": None, "f1_ontime": None,
            "f1_effective": None, "recall_completed": None, "fpr": None,
            "benign_on_time_rate": None, "n_labelled": 0,
        }

    def _f1(df_sub):
        y = df_sub["_label"].astype(int)
        p = df_sub["_pred"].astype(int)
        tp = int(((y == 1) & (p == 1)).sum())
        fp = int(((y == 0) & (p == 1)).sum())
        fn = int(((y == 1) & (p == 0)).sum())
        denom = 2 * tp + fp + fn
        return 2 * tp / denom if denom > 0 else None

    # A3 fix: completed/on_time need _pred.notna() (used for F1/recall/FPR)
    completed = labelled[labelled["_pred"].notna() & 
                         labelled["status"].isin(["on_time", "late_completed"])]
    on_time = labelled[labelled["_pred"].notna() & 
                       (labelled["status"] == "on_time")]

    # TAR: timely attack recall (all attacks in denominator, Eq. 37)
    attacks = labelled[labelled["_label"] == 1]
    if len(attacks) > 0:
        timely_detected = attacks[
            (attacks["status"] == "on_time") & (attacks["_pred"] == 1)
        ]
        tar = len(timely_detected) / len(attacks)
    else:
        tar = None

    # F1_effective: F1 on all offered; miss → benign prediction
    # for attacks this becomes FN; for benign this is TN
    eff = labelled.copy()
    # A3 fix: pred None with on_time status → treat as 0 (miss)
    eff["_pred_eff"] = eff.apply(
        lambda r: r["_pred"] if (r["status"] in ("on_time", "late_completed") 
                                  and pd.notna(r["_pred"])) else 0,
        axis=1,
    )
    y = eff["_label"].astype(int)
    p = eff["_pred_eff"].astype(int)
    tp = int(((y == 1) & (p == 1)).sum())
    fp = int(((y == 0) & (p == 1)).sum())
    fn = int(((y == 1) & (p == 0)).sum())
    denom = 2 * tp + fp + fn
    f1_effective = 2 * tp / denom if denom > 0 else None

    # recall_completed: over completed (both on-time and late)
    if len(completed) > 0:
        attacks_completed = completed[completed["_label"] == 1]
        if len(attacks_completed) > 0:
            recall_completed = float(
                (attacks_completed["_pred"] == 1).mean()
            )
        else:
            recall_completed = None
    else:
        recall_completed = None

    # FPR over benign completed
    if len(completed) > 0:
        benigns = completed[completed["_label"] == 0]
        fpr = float((benigns["_pred"] == 1).mean()) if len(benigns) > 0 else None
    else:
        fpr = None

    # benign_on_time_rate
    if len(labelled) > 0:
        benigns_all = labelled[labelled["_label"] == 0]
        if len(benigns_all) > 0:
            benign_on_time_rate = float((benigns_all["status"] == "on_time").mean())
        else:
            benign_on_time_rate = None
    else:
        benign_on_time_rate = None

    return {
        "tar": tar,
        "f1_completed": _f1(completed),
        "f1_ontime": _f1(on_time),
        "f1_effective": f1_effective,
        "recall_completed": recall_completed,
        "fpr": fpr,
        "benign_on_time_rate": benign_on_time_rate,
        "n_labelled": len(labelled),
    }


def main():
    ap = argparse.ArgumentParser(description="Join NDJSON labels with requests CSV")
    ap.add_argument("--ndjson", required=True, help="Path to flows.ndjson")
    ap.add_argument("--requests", required=True, help="Path to m5_requests.csv")
    ap.add_argument("--label-mode", required=True,
                    choices=["file", "attacker_ip", "table"])
    ap.add_argument("--slice-label", choices=["benign", "attack"])
    ap.add_argument("--attacker-ips", help="CSV of attacker IPs")
    ap.add_argument("--table", help="Path to label table CSV")
    ap.add_argument("--out", required=True, help="Output CSV path")
    args = ap.parse_args()

    attacker_set = set(args.attacker_ips.split(",")) if args.attacker_ips else None
    result = join_labels(
        ndjson_path=Path(args.ndjson),
        requests_csv=Path(args.requests),
        label_mode=args.label_mode,
        slice_label=args.slice_label,
        attacker_ips=attacker_set,
        table_path=Path(args.table) if args.table else None,
    )
    df = result["df"]
    metrics = compute_offline_metrics(df)

    out_path = Path(args.out)
    df.to_csv(out_path, index=False)

    print(f"[join_labels] n_ndjson={result['n_ndjson']} "
          f"n_requests={result['n_requests']} "
          f"n_matched={result['n_matched']} "
          f"label_coverage={result['label_coverage']:.3f}")
    print(f"[join_labels] metrics: {json.dumps(metrics, indent=2)}")
    print(f"[join_labels] wrote {out_path}")


if __name__ == "__main__":
    main()
