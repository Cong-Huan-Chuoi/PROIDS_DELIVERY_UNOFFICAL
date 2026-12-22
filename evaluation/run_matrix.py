#!/usr/bin/env python3
"""PRO-IDS Test Matrix Runner (design v1.1 §9, §15.3).

Test selection:
  --tier N                          Chọn tier cụ thể (1-5)
  --all-tiers                       Search across all tiers
  --scenarios A,B5,F3               Filter theo scenario
  --policies P,R                    Filter theo policy
  --datasets ATK1,BEN               Filter theo dataset
  --reps 1,2                        Filter theo rep
  --cells "ATK1:B5:P,ATK1:B5:R"     Explicit cells (overrides tier + filters)
  --netem-mode {both,edge_egress}   Override netem.mode
  --dry-run                         In run list, không thực thi
  --resume                          Skip runs valid=true

Default: if no --tier and no --cells and no --all-tiers, defaults to tier 1.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml


# ============================================================
# Matrix definitions (§9)
# ============================================================

TIERS = {
    1: {"datasets": ["ATK1"], "scenarios": ["A", "B5", "F3", "G3", "H6"],
        "policies": ["P", "R", "L"], "reps": [1, 2, 3]},
    2: [
        {"datasets": ["ATK1"], "scenarios": ["B3", "G5", "G6"],
         "policies": ["P", "R", "L"], "reps": [1]},
        # BEN disabled until proper benign pcap provided
        # {"datasets": ["BEN"], "scenarios": ["A", "B5"],
        #  "policies": ["P", "R", "L"], "reps": [1]},
    ],
    3: [{"datasets": ["ATK1"],
         "scenarios": ["C1", "C4", "D3", "E1", "E3", "F1", "F2", "H5"],
         "policies": ["P", "R", "L"], "reps": [1]}],
    4: [{"datasets": ["ATK2"], "scenarios": ["A", "B5", "F3", "G3", "H6"],
         "policies": ["P", "R", "L"], "reps": [1]}],
    5: [{"datasets": ["ATK1"], "scenarios": ["A", "B5"],
         "policies": ["P", "R", "L"], "reps": [1], "_K_override": "high"}],
}


# ============================================================
# Helpers
# ============================================================

def load_yaml(path: Path):
    with path.open() as f:
        return yaml.safe_load(f)


def find_project_root() -> Path:
    here = Path(__file__).resolve().parent
    for p in [here, *here.parents]:
        if (p / "experiment.yaml").exists():
            return p
    raise FileNotFoundError("experiment.yaml not found in parent directories")


def make_run_id(tier, dataset, scenario, policy, K_slot, rep) -> str:
    return f"{tier}_{dataset}_{scenario}_{policy}_K{K_slot}_r{rep}"


def parse_csv_arg(value: str | None):
    if not value:
        return None
    return [v.strip() for v in value.split(",") if v.strip()]


def parse_cells(value: str | None):
    """Parse 'DS:SCN:POL, ...' into list of dicts."""
    if not value:
        return None
    cells = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":")
        if len(parts) != 3:
            raise ValueError(f"Cell phải có dạng DS:SCN:POL, nhận: {item}")
        cells.append({
            "dataset": parts[0].strip(),
            "scenario": parts[1].strip(),
            "policy": parts[2].strip(),
        })
    return cells


def expand_tier(tier_num: int) -> list[dict]:
    t = TIERS.get(tier_num)
    if t is None:
        raise ValueError(f"Tier không hợp lệ: {tier_num} (có 1-5)")

    blocks = [t] if isinstance(t, dict) else t

    runs = []
    for block in blocks:
        K_slot = block.get("_K_override", "low")
        for ds in block["datasets"]:
            for sc in block["scenarios"]:
                for rep in block["reps"]:
                    for pol in block["policies"]:
                        runs.append({
                            "tier": tier_num,
                            "dataset": ds,
                            "scenario": sc,
                            "policy": pol,
                            "rep": rep,
                            "K_slot": K_slot,
                        })
    return runs


def filter_runs(runs: list[dict], f: dict) -> list[dict]:
    """Apply AND filter."""
    out = list(runs)
    if f.get("scenarios"):
        s = set(f["scenarios"])
        out = [r for r in out if r["scenario"] in s]
    if f.get("policies"):
        p = set(f["policies"])
        out = [r for r in out if r["policy"] in p]
    if f.get("datasets"):
        d = set(f["datasets"])
        out = [r for r in out if r["dataset"] in d]
    if f.get("reps"):
        rp = set(f["reps"])
        out = [r for r in out if r["rep"] in rp]
    return out


def validate_dataset_pcaps(config, used_datasets):
    """A5: fail fast if same pcap used for datasets with conflicting labels."""
    from collections import defaultdict
    pcap_to_datasets = defaultdict(list)
    for ds, cfg in config["datasets"].items():
        if ds not in used_datasets:
            continue
        if cfg.get("label_mode") == "file":
            pcap_to_datasets[cfg["pcap"]].append((ds, cfg.get("label")))
    issues = []
    for pcap, entries in pcap_to_datasets.items():
        labels = {lbl for _, lbl in entries}
        if len(labels) > 1:
            ds_list = ", ".join(f"{ds}({lbl})" for ds, lbl in entries)
            issues.append(
                f"PCAP '{pcap}' used for conflicting labels: {ds_list}. "
                f"Use separate PCAPs or label_mode: attacker_ip"
            )
    return issues


def validate_filter_args(args, config, scenarios):
    """Validate CLI filter args against known sets. Fail fast.

    Called BEFORE filtering so invalid names always fail even if they
    would produce an empty run list.
    """
    valid_ds = set(config["datasets"].keys())
    valid_pol = set(config["policies"].keys())
    valid_sc = set(scenarios.keys())

    errors = []
    if args.scenarios:
        for s in parse_csv_arg(args.scenarios):
            if s not in valid_sc:
                errors.append(f"Scenario không tồn tại: {s} (có: {sorted(valid_sc)})")
    if args.policies:
        for p in parse_csv_arg(args.policies):
            if p not in valid_pol:
                errors.append(f"Policy không tồn tại: {p} (có: {sorted(valid_pol)})")
    if args.datasets:
        for d in parse_csv_arg(args.datasets):
            if d not in valid_ds:
                errors.append(f"Dataset không tồn tại: {d} (có: {sorted(valid_ds)})")
    if args.cells:
        try:
            cells = parse_cells(args.cells) or []
        except ValueError as e:
            errors.append(str(e))
            cells = []
        for c in cells:
            if c["dataset"] not in valid_ds:
                errors.append(f"Cell dataset không tồn tại: {c['dataset']}")
            if c["policy"] not in valid_pol:
                errors.append(f"Cell policy không tồn tại: {c['policy']}")
            if c["scenario"] not in valid_sc:
                errors.append(f"Cell scenario không tồn tại: {c['scenario']}")
    if args.tier is not None and args.tier not in TIERS:
        errors.append(f"Tier không tồn tại: {args.tier} (có: {sorted(TIERS)})")

    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


def validate_references(runs, config, scenarios):
    """Post-filter sanity check. Kept for defense."""
    valid_ds = set(config["datasets"].keys())
    valid_pol = set(config["policies"].keys())
    valid_sc = set(scenarios.keys())
    for r in runs:
        if r["dataset"] not in valid_ds:
            raise ValueError(f"Dataset không tồn tại: {r['dataset']}")
        if r["policy"] not in valid_pol:
            raise ValueError(f"Policy không tồn tại: {r['policy']}")
        if r["scenario"] not in valid_sc:
            raise ValueError(f"Scenario không tồn tại: {r['scenario']}")


def block_shuffle(runs: list[dict], seed: int) -> list[dict]:
    rng = random.Random(seed)
    blocks: dict[tuple, list[dict]] = {}
    for r in runs:
        key = (r["tier"], r["dataset"], r["scenario"], r["rep"])
        blocks.setdefault(key, []).append(r)

    for key in blocks:
        rng.shuffle(blocks[key])

    block_keys = list(blocks.keys())
    rng.shuffle(block_keys)

    return [r for key in block_keys for r in blocks[key]]


def load_valid_runs(suite_dir: Path) -> set[str]:
    valid = set()
    runs_dir = suite_dir / "runs"
    if not runs_dir.exists():
        return valid
    for meta_file in runs_dir.glob("*/meta.json"):
        try:
            meta = json.loads(meta_file.read_text())
            if meta.get("valid") is True and meta.get("run_id"):
                valid.add(meta["run_id"])
        except (json.JSONDecodeError, KeyError, OSError):
            continue
    return valid


def load_existing_netem_modes(suite_dir: Path) -> set[str]:
    modes = set()
    runs_dir = suite_dir / "runs"
    if not runs_dir.exists():
        return modes
    for meta_file in runs_dir.glob("*/meta.json"):
        try:
            meta = json.loads(meta_file.read_text())
            if meta.get("netem_mode"):
                modes.add(meta["netem_mode"])
        except (json.JSONDecodeError, KeyError, OSError):
            continue
    return modes


def print_plan(runs, netem_mode, filter_desc, suite_dir, existing_modes, K_low):
    print(f"\n{'=' * 60}")
    print(f"KẾ HOẠCH CHẠY: {len(runs)} runs")
    print(f"{'=' * 60}")
    for k in ("tier", "all_tiers", "scenarios", "policies", "datasets", "reps"):
        v = filter_desc.get(k)
        if v is not None:
            print(f"  {k:<10}: {v}")
    print(f"  netem_mode: {netem_mode}")
    print(f"  K_low:      {K_low}")
    print(f"  suite_dir:  {suite_dir}")

    if existing_modes and netem_mode not in existing_modes:
        print(f"\n  ⚠  Suite đã có runs mode={sorted(existing_modes)}; lần này "
              f"mode={netem_mode}. Hai mode không so sánh trực tiếp được (§14.7).")

    print(f"\nRUN LIST (block-shuffled):")
    for i, r in enumerate(runs, 1):
        rid = make_run_id(r["tier"], r["dataset"], r["scenario"],
                          r["policy"], r["K_slot"], r["rep"])
        print(f"  {i:3d}. {rid}")


# ============================================================
# Main
# ============================================================

def main():
    ap = argparse.ArgumentParser(
        description="PRO-IDS test matrix runner (design v1.1 §15.3)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Ví dụ:
  # Smoke test: 1 cell duy nhất (default tier 1)
  python run_matrix.py --scenarios B5 --policies R --datasets ATK1 --reps 1

  # Tier 1 đầy đủ
  python run_matrix.py --tier 1 --resume

  # Tier 5 (trục tải K_high) — phải explicit
  python run_matrix.py --tier 5

  # Search across all tiers
  python run_matrix.py --all-tiers --scenarios B5 --policies R

  # Explicit cells (override tất cả)
  python run_matrix.py --cells "ATK1:B5:P,ATK1:B5:R"

  # Dry-run
  python run_matrix.py --tier 1 --dry-run
""",
    )
    ap.add_argument("--tier", type=int, default=None, help="Tier 1-5 (§9)")
    ap.add_argument("--all-tiers", action="store_true",
                    help="Search across all tiers (khi không có --tier/--cells)")
    ap.add_argument("--scenarios", default=None, help="CSV scenario IDs")
    ap.add_argument("--policies", default=None, help="CSV policy IDs")
    ap.add_argument("--datasets", default=None, help="CSV dataset slots")
    ap.add_argument("--reps", default=None, help="CSV rep numbers (1-indexed)")
    ap.add_argument("--cells", default=None,
                    help='Explicit cells "DS:SCN:POL,..." (overrides all)')
    ap.add_argument("--netem-mode", default=None, choices=["both", "edge_egress"],
                    help="Override netem.mode for this session")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print run list without executing")
    ap.add_argument("--resume", action="store_true",
                    help="Skip runs already valid=true in suite_dir")
    ap.add_argument("--suite-dir", default=None,
                    help="Suite output directory (default: auto-created)")
    ap.add_argument("--order-seed", type=int, default=None,
                    help="Override suite.order_seed")
    ap.add_argument("--run-one-path", default=None,
                    help="Path to run_one.py (default: <suite>/run_one.py)")
    args = ap.parse_args()

    # A6a: --resume requires --suite-dir (auto-generated timestamps won't match)
    if args.resume and not args.suite_dir:
        print("ERROR: --resume cần --suite-dir (suite_id auto sinh mới mỗi lần gọi)",
              file=sys.stderr)
        sys.exit(1)

    # Load
    root = find_project_root()
    config = load_yaml(root / "experiment.yaml")
    scenarios = load_yaml(root / "scenarios.yaml")

    # Validate CLI args FIRST (fail fast, before any filter)
    validate_filter_args(args, config, scenarios)

    netem_mode = args.netem_mode or config["netem"]["mode"]
    K_low = config["load"]["K_low"]

    # Suite dir
    if args.suite_dir:
        suite_dir = Path(args.suite_dir).expanduser().resolve()
    else:
        suite_id = f"suite_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
        suite_dir = root / "test_suite" / "results" / suite_id

    # Build runs
    runs: list[dict] = []

    if args.cells:
        cells = parse_cells(args.cells)
        if not cells:
            print("ERROR: --cells rỗng.", file=sys.stderr)
            sys.exit(1)
        for c in cells:
            runs.append({
                "tier": 0,
                "dataset": c["dataset"],
                "scenario": c["scenario"],
                "policy": c["policy"],
                "rep": 1,
                "K_slot": "low",
            })
    else:
        # Determine which tiers to expand
        if args.tier is not None:
            tiers_to_use = [args.tier]
        elif args.all_tiers:
            tiers_to_use = sorted(TIERS.keys())
        else:
            # Default: tier 1. Other tiers require explicit --tier or --all-tiers.
            tiers_to_use = [1]

        for t in tiers_to_use:
            runs.extend(expand_tier(t))

        f = {
            "scenarios": parse_csv_arg(args.scenarios),
            "policies": parse_csv_arg(args.policies),
            "datasets": parse_csv_arg(args.datasets),
            "reps": [int(x) for x in parse_csv_arg(args.reps)] if args.reps else None,
        }
        runs = filter_runs(runs, f)

    if not runs:
        print("Không có run nào khớp bộ lọc.", file=sys.stderr)
        sys.exit(0)

    try:
        validate_references(runs, config, scenarios)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    # A5: pcap label conflict check (only for datasets actually used)
    used_datasets = {r["dataset"] for r in runs}
    pcap_issues = validate_dataset_pcaps(config, used_datasets)
    if pcap_issues:
        for e in pcap_issues:
            print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    # Block shuffle
    seed = args.order_seed if args.order_seed is not None else config["suite"]["order_seed"]
    runs = block_shuffle(runs, seed)

    # Resume
    if args.resume:
        valid = load_valid_runs(suite_dir)
        before = len(runs)
        runs = [r for r in runs if make_run_id(r["tier"], r["dataset"], r["scenario"],
                                               r["policy"], r["K_slot"], r["rep"]) not in valid]
        print(f"[RESUME] {before - len(runs)}/{before} runs đã valid=true, "
              f"còn {len(runs)} sẽ chạy.")
        if not runs:
            print("Không còn gì để chạy.")
            sys.exit(0)

    # Print
    filter_desc = {
        "tier": args.tier,
        "all_tiers": args.all_tiers or None,
        "scenarios": args.scenarios,
        "policies": args.policies,
        "datasets": args.datasets,
        "reps": args.reps,
        "cells": args.cells,
    }
    existing_modes = load_existing_netem_modes(suite_dir)
    print_plan(runs, netem_mode, filter_desc, suite_dir, existing_modes, K_low)

    if args.dry_run:
        print(f"\n[DRY-RUN] Không thực thi. "
              f"(Sẽ chạy {len(runs)} runs.)")
        sys.exit(0)

    # Find run_one.py — sibling of run_matrix.py (same dir)
    if args.run_one_path:
        run_one_path = Path(args.run_one_path).expanduser().resolve()
    else:
        run_one_path = Path(__file__).resolve().parent / "run_one.py"
    if not run_one_path.exists():
        print(f"ERROR: run_one.py không tìm thấy tại {run_one_path}", file=sys.stderr)
        print(f"Hint: --run-one-path /path/to/run_one.py", file=sys.stderr)
        sys.exit(1)

    # Prepare suite dir
    suite_dir.mkdir(parents=True, exist_ok=True)
    (suite_dir / "runs").mkdir(exist_ok=True)
    shutil.copy(root / "experiment.yaml", suite_dir / "experiment.yaml")
    shutil.copy(root / "scenarios.yaml", suite_dir / "scenarios.yaml")

    filter_log = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "filter": filter_desc,
        "cells": args.cells,
        "netem_mode": netem_mode,
        "order_seed": seed,
        "resume": args.resume,
        "n_runs": len(runs),
        "run_ids": [make_run_id(r["tier"], r["dataset"], r["scenario"],
                                 r["policy"], r["K_slot"], r["rep"]) for r in runs],
    }
    (suite_dir / "suite_filter.json").write_text(json.dumps(filter_log, indent=2))

    # B11: warn if reboot_edge_every_n_runs > 0 (orchestrator runs on Edge)
    _reboot_n = config["suite"].get("reboot_edge_every_n_runs", 0)
    if _reboot_n and int(_reboot_n) > 0:
        print(f"\n⚠  reboot_edge_every_n_runs={_reboot_n} is NOT enforced "
              f"(orchestrator runs on Edge; reboot would kill run_matrix). "
              f"Set to 0, or run in chunks with manual reboot between.")

    # Execute
    max_retries = config["suite"]["max_retries"]
    failed: list[str] = []

    for i, r in enumerate(runs, 1):
        rid = make_run_id(r["tier"], r["dataset"], r["scenario"],
                          r["policy"], r["K_slot"], r["rep"])
        print(f"\n{'=' * 60}\n[{i}/{len(runs)}] {rid}\n{'=' * 60}")

        cmd = [
            sys.executable, str(run_one_path),
            "--dataset", r["dataset"],
            "--scenario", r["scenario"],
            "--policy", r["policy"],
            "--K", {"low": "K_low", "high": "K_high"}.get(r["K_slot"], r["K_slot"]),
            "--rep", str(r["rep"]),
            "--suite-dir", str(suite_dir),
            "--netem-mode", netem_mode,
            "--run-id", rid,
        ]

        ok = False
        for attempt in range(0, max_retries + 1):
            if attempt > 0:
                print(f"[RETRY {attempt}/{max_retries}] {rid}")
            result = subprocess.run(cmd)
            if result.returncode == 0:
                ok = True
                break

        if not ok:
            failed.append(rid)
            print(f"[FAIL] {rid}")

    print(f"\n{'=' * 60}\nMATRIX COMPLETE\n{'=' * 60}")
    print(f"Tổng:  {len(runs)} runs")
    print(f"Fail:  {len(failed)}")
    if failed:
        for rid in failed:
            print(f"  - {rid}")
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
