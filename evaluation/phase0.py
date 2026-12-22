#!/usr/bin/env python3
"""Phase 0 gates (design v1.1 §8).

Currently implemented:
  - P0.1 (environment)
  - P0.8 (netem verify per scenario)

Others are scaffold — print instructions for manual run or delegate
to run_one.py with special params.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib.netem import NetemManager, setup_ssh_control, run_local, run_ssh
from lib.health import snapshot_system, preflight_edge, preflight_cloud


def find_project_root() -> Path:
    here = Path(__file__).resolve().parent
    for p in [here, *here.parents]:
        if (p / "experiment.yaml").exists():
            return p
    raise FileNotFoundError("experiment.yaml not found")


def detect_iface(ip: str) -> str | None:
    r = run_local(f"ip -o -4 addr show | grep '{ip}' | awk '{{print $2}}'")
    lines = [x.strip() for x in r.stdout.strip().splitlines() if x.strip()]
    return lines[0] if lines else None


# ============================================================
# P0.1 — Environment
# ============================================================

def p0_1(config: dict) -> dict:
    """Check environment: tmux, sudo, ssh, nproc, RAM, interfaces, no stray procs."""
    print("\n[P0.1] Environment check")
    issues = []
    info = {"timestamp": time.time()}

    # System info
    snap = snapshot_system()
    info["system"] = snap
    print(f"  nproc={snap.get('nproc')} load={snap.get('loadavg_1min'):.2f}")

    # tmux
    r = run_local("which tmux")
    if r.returncode != 0:
        issues.append("tmux not installed")
    else:
        info["tmux_path"] = r.stdout.strip()

    # stress-ng
    r = run_local("which stress-ng")
    if r.returncode != 0:
        issues.append("stress-ng not installed (needed for H6)")
    else:
        info["stress_ng_path"] = r.stdout.strip()

    # N1: Edge sudo NOPASSWD — check ALL commands including env
    _sudo_fail = []
    for _cmd in ("env true", "tc -V", "ip -V", "iptables -V"):
        r = run_local(f"sudo -n {_cmd} 2>&1")
        if r.returncode != 0:
            _sudo_fail.append(_cmd.split()[0])
    if _sudo_fail:
        issues.append(f"Edge sudo -n failed for: {', '.join(_sudo_fail)}")
        issues.append(
            "  Fix (simplest for lab): sudo tee /etc/sudoers.d/proids <<'EOF'\n"
            "cuong ALL=(ALL) NOPASSWD: ALL\nEOF\n"
            "  Or restricted: cuong ALL=(ALL) NOPASSWD: "
            "/usr/bin/env, /usr/sbin/tc, /usr/sbin/ip, /usr/sbin/iptables, "
            "/usr/bin/stress-ng, /usr/bin/pkill, /usr/bin/java"
        )
    else:
        info["sudo_nopasswd_edge"] = True

    # Interface detection
    edge_ip = config["env"]["edge_data_ip"]
    edge_if = detect_iface(edge_ip)
    info["edge_if"] = edge_if
    if edge_if is None:
        issues.append(f"No interface with IP {edge_ip}")
    elif edge_if == "enp0s8":
        issues.append(f"edge_if={edge_if} (management network?), expected enp0s9")

    # SSH control to Cloud
    cloud_ssh = f"{config['env']['cloud_ctrl_user']}@{config['env']['cloud_ctrl_host']}"
    ssh_cp = f"/tmp/proids-p0-{time.time_ns()}.sock"
    ssh_r = setup_ssh_control(cloud_ssh, ssh_cp)
    info["cloud_ssh"] = cloud_ssh
    info["cloud_ssh_ok"] = ssh_r["ok"]
    if not ssh_r["ok"]:
        issues.append(f"Cloud SSH failed: {ssh_r.get('error')}")
        issues.append(f"  Fix: ssh-copy-id {cloud_ssh}")

    # B4: Cloud sudo — check tc
    if ssh_r["ok"]:
        r = run_ssh(cloud_ssh, "sudo -n tc -V 2>&1",
                    control_path=ssh_cp, timeout=10)
        info["sudo_nopasswd_cloud"] = r.returncode == 0
        if r.returncode != 0:
            issues.append(f"Cloud sudo -n tc failed: {r.stderr.strip()[:80]}")
            issues.append(
                "  Fix on Cloud: echo 'cuong ALL=(ALL) NOPASSWD: /usr/sbin/tc' "
                "| sudo tee /etc/sudoers.d/proids"
            )

        # Cloud interface detection
        cloud_ip = config["env"]["cloud_data_ip"]
        r = run_ssh(cloud_ssh,
                    f"ip -o -4 addr show | grep '{cloud_ip}' | awk '{{print $2}}'",
                    control_path=ssh_cp, timeout=10)
        cloud_if = r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
        info["cloud_if"] = cloud_if

    # Edge preflight (no stray procs, no netem, no iptables)
    pre = preflight_edge()
    info["preflight_edge"] = pre
    if not pre["ok"]:
        issues.extend(pre["issues"])

    # Cloud preflight
    if ssh_r["ok"]:
        prec = preflight_cloud(cloud_ssh, ssh_cp,
                               config["env"]["cloud_data_ip"],
                               config["env"]["cloud_port"])
        info["preflight_cloud"] = prec
        if not prec["ok"]:
            issues.extend(prec["issues"])

    # PCAPs exist
    pcap_dir = Path(config["env"]["pcap_dir"]).expanduser()
    for ds, cfg in config["datasets"].items():
        pcap = pcap_dir / cfg["pcap"]
        if not pcap.exists():
            issues.append(f"PCAP missing: {pcap} (dataset {ds})")

    info["issues"] = issues
    info["ok"] = len(issues) == 0

    print(f"  → {'PASS' if info['ok'] else 'FAIL'}")
    for iss in issues:
        print(f"    ⚠  {iss}")
    return info


# ============================================================
# P0.8 — Netem verify per scenario
# ============================================================

def p0_8(config: dict, scenarios: dict, skip_replay: bool = True) -> dict:
    """Apply each scenario's phase 0 (no replay), ping to verify."""
    print("\n[P0.8] Netem verify per scenario (ping only)")
    issues = []
    results = {}

    # Setup
    edge_if = config["env"]["edge_data_if"]
    if edge_if == "auto":
        edge_if = detect_iface(config["env"]["edge_data_ip"])

    cloud_ssh = None
    cloud_if = None
    ssh_cp = None
    if config["netem"]["mode"] == "both":
        cloud_ssh = f"{config['env']['cloud_ctrl_user']}@{config['env']['cloud_ctrl_host']}"
        ssh_cp = f"/tmp/proids-p08-{time.time_ns()}.sock"
        r = setup_ssh_control(cloud_ssh, ssh_cp)
        if not r["ok"]:
            issues.append(f"SSH setup failed: {r.get('error')}")
            return {"ok": False, "issues": issues}
        cloud_ip = config["env"]["cloud_data_ip"]
        r = run_ssh(cloud_ssh,
                    f"ip -o -4 addr show | grep '{cloud_ip}' | awk '{{print $2}}'",
                    control_path=ssh_cp, timeout=10)
        cloud_if = r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
        if not cloud_if:
            issues.append("Cloud interface not detected")
            return {"ok": False, "issues": issues}

    netem = NetemManager(
        mode=config["netem"]["mode"],
        edge_if=edge_if,
        cloud_if=cloud_if,
        cloud_ssh=cloud_ssh,
        ssh_control_path=ssh_cp,
        cloud_ip=config["env"]["cloud_data_ip"],
        loss_basis=config["netem"]["loss_basis"],
        jitter_split=config["netem"]["jitter_split"],
        skew_max_ms=config["gates"]["netem_skew_max_ms"],
    )

    # Baseline ping
    print("  Baseline ping (no netem, 50 packets)...")
    netem.reset()
    time.sleep(1.0)
    baseline = netem.ping_baseline(50)
    print(f"    baseline median={baseline.get('median_ms')} ms "
          f"loss={baseline.get('loss_pct')}%")
    results["baseline"] = baseline

    # Each scenario phase 0
    for scen_id in sorted(scenarios):
        scen = scenarios[scen_id]
        if "fault" in scen:
            continue  # skip fault scenarios (no netem)
        phase0 = scen["phases"][0]

        # B12: skip only if truly empty (A scenario) — rate-only E1/E3/E4 still test
        if (not phase0.get("delay_ms") and not phase0.get("loss_pct")
            and not phase0.get("rate")):
            continue

        print(f"  {scen_id}: delay={phase0.get('delay_ms')}ms "
              f"jitter={phase0.get('jitter_ms')}ms "
              f"loss={phase0.get('loss_pct')}% "
              f"rate={phase0.get('rate')}")

        netem.reset()
        time.sleep(0.5)
        netem.apply(phase0, action="replace")
        time.sleep(1.0)

        # B12: 100 pings + full verify (delay + loss)
        ping_count = 100
        verify = netem.verify(
            phase0, ping_count=ping_count,
            baseline_ms=baseline.get("median_ms"),
            rtt_tol_frac=config["gates"]["netem_rtt_tol_frac"],
            rtt_tol_ms_min=config["gates"]["netem_rtt_tol_ms_min"],
            loss_tol_abs=config["gates"]["netem_loss_tol_abs"],
        )
        expected_rtt = verify.get("expected_rtt_ms", 0)
        observed = verify.get("observed_median_ms")
        ok = verify.get("passed", False)

        results[scen_id] = {
            "phase0": phase0,
            "baseline_median_ms": baseline.get("median_ms"),
            "expected_rtt_ms": expected_rtt,
            "observed_median_ms": observed,
            "expected_loss_pct": verify.get("expected_loss_pct"),
            "observed_loss_pct": verify.get("observed_loss_pct"),
            "tolerance_ms": verify.get("tolerance_ms"),
            "issues": verify.get("issues", []),
            "ok": ok,
        }
        status = "PASS" if ok else "FAIL"
        print(f"    {status}: RTT expected≈{expected_rtt:.1f}ms obs={observed}ms, "
              f"loss exp={verify.get('expected_loss_pct')}% obs={verify.get('observed_loss_pct')}%")
        if not ok:
            for iss in verify.get("issues", []):
                print(f"      ⚠  {iss}")
            issues.append(f"{scen_id}: {verify.get('issues', ['unknown'])[:1]}")

    # Cleanup
    netem.reset()
    clean = netem.is_clean()
    if not clean["clean"]:
        issues.append(f"Cleanup not clean: {clean['issues']}")

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "results": results,
    }


# ============================================================
# Stubs for remaining P0 gates
# ============================================================

def _stub(step_id: str, description: str, instructions: str) -> dict:
    print(f"\n[{step_id}] {description}")
    print(f"  → NOT AUTOMATED. Instructions:")
    for line in instructions.split("\n"):
        print(f"    {line}")
    return {"ok": None, "automated": False, "instructions": instructions}


def p0_2(config):
    return _stub(
        "P0.2", "Smoke test (proids-edge-on-tee + tiny replay)",
        "Run manually:\n"
        "  1. PROIDS_DECISION_MODE=auto PROIDS_FORCE_ROUTE=auto "
        "proids-edge-on-tee\n"
        "  2. In another terminal: proids-replay-auto <small.pcap> 600\n"
        "  3. Check: pipeline PASS, flows.ndjson exists, t0_mono increases\n"
        "  Or use: python run_one.py --dataset BEN --scenario A --policy P "
        "--K 1 --rep 1 --suite-dir /tmp/p02 --netem-mode edge_egress"
    )


def p0_3(config):
    return _stub(
        "P0.3", "Label check (NDJSON fields, request_id ↔ line mapping)",
        "After P0.2 run, check:\n"
        "  wc -l <log_dir>/flows.ndjson  # should ≈ offered_requests\n"
        "  head -1 <log_dir>/flows.ndjson | python3 -m json.tool\n"
        "  Check for: src_ip, dst_ip, request_id\n"
        "  Verify: request_id suffix (e.g. _req_000800) == NDJSON line index\n"
        "  Compare with m5_requests.csv rows\n"
        "  Then: python -m analysis.join_labels --ndjson <path> "
        "--requests <path> --label-mode file --slice-label benign "
        "--out /tmp/test_joined.csv"
    )


def p0_4(config):
    return _stub(
        "P0.4", "Policy assert (P, R, L runs check)",
        "Run 3 short runs:\n"
        "  for pol in P R L; do\n"
        "    python run_one.py --dataset BEN --scenario A --policy $pol "
        "--K 1 --rep 1 --suite-dir /tmp/p04_$pol --netem-mode edge_egress\n"
        "  done\n"
        "Then check validity.json has V5_policy passed for each."
    )


def p0_5(config):
    return _stub(
        "P0.5", "K calibration (P, A, ATK1 × K ∈ {1, 2, 4, 8, 16})",
        "For each K in 1 2 4 8 16:\n"
        "  python run_one.py --dataset ATK1 --scenario A --policy P "
        "--K $K --rep 1 --suite-dir /tmp/p05_K$K --netem-mode edge_egress\n"
        "  Then check validity.json V4 (pcap_drop ≤ 1%), V7 (offered ≥ 300)\n"
        "Decision: K_low = 1 if all pass; K_high = max K passing\n"
        "Update experiment.yaml: load.K_high = <result>"
    )


def p0_6(config):
    return _stub(
        "P0.6", "Repeatability (3× at K_low)",
        "Run 3 times:\n"
        "  for r in 1 2 3; do\n"
        "    python run_one.py --dataset ATK1 --scenario A --policy P "
        "--K 1 --rep $r --suite-dir /tmp/p06_r$r --netem-mode edge_egress\n"
        "  done\n"
        "Compute DMR (max-min) across 3 reps; should ≤ repeat_dmr_spread_max (0.03)"
    )


def p0_7(config):
    return _stub(
        "P0.7", "Class separation AUROC",
        "After P0.3+P0.6 runs, check probability_attack distribution on "
        "labelled data:\n"
        "  Compute AUROC of probability_attack vs true_label (from NDJSON+label_mode)\n"
        "  Threshold: auroc_min (0.7) from experiment.yaml\n"
        "  If AUROC < 0.7 → OOD warning (design v1.1 §5.4): still run matrix "
        "but report system metrics only."
    )


def p0_9(config):
    return _stub(
        "P0.9", "Bandwidth + M2 (rate 1mbit, 256kbit)",
        "Apply netem rate=1mbit (no replay, 30s), read m2_monitoring.jsonl:\n"
        "  Check rtt_ms and tau_hat_bps values\n"
        "Repeat with rate=256kbit\n"
        "Expected: tau_hat_bps ≈ (bytes_sent + bytes_recv) * 8 / RTT (probe ~380B)\n"
        "Not a pass/fail gate — observes M2 behavior."
    )


def p0_10(config):
    return _stub(
        "P0.10", "Fault behavior (H5, H6)",
        "Run:\n"
        "  python run_one.py --dataset BEN --scenario H5 --policy P "
        "--K 1 --rep 1 --suite-dir /tmp/p010_h5 --netem-mode edge_egress\n"
        "  python run_one.py --dataset BEN --scenario H6 --policy P "
        "--K 1 --rep 1 --suite-dir /tmp/p010_h6 --netem-mode edge_egress\n"
        "Check fault_timeline.jsonl has activate/deactivate records\n"
        "Check cloud_service_ok transitions in m2_monitoring.jsonl"
    )


def p0_11(config, suite_dir):
    return _stub(
        "P0.11", "Phase coverage",
        "From P0.5/P0.6 runs, count requests per phase_len_s window "
        "(60s). Should be ≥ min_requests_per_phase (60).\n"
        "If not: increase K_dynamic or extend slice_s"
    )


# ============================================================
# Main
# ============================================================

def main():
    ap = argparse.ArgumentParser(description="Phase 0 gates")
    ap.add_argument("--step", required=True,
                    help="P0.1 | P0.2 | ... | P0.11 | all")
    ap.add_argument("--out", default=None,
                    help="Output dir for phase0 reports")
    args = ap.parse_args()

    root = find_project_root()
    config = yaml.safe_load((root / "experiment.yaml").read_text())
    scenarios = yaml.safe_load((root / "scenarios.yaml").read_text())

    out_dir = Path(args.out) if args.out else root / "test_suite" / "results" / "phase0"
    out_dir.mkdir(parents=True, exist_ok=True)

    step = args.step.upper()

    if step == "ALL":
        print("Running AUTOMATED P0 gates: P0.1 (env), P0.8 (netem verify)...")
        r1 = p0_1(config)
        (out_dir / "p0_1_env.json").write_text(json.dumps(r1, indent=2))
        if not r1["ok"]:
            print("\n[STOP] P0.1 failed. Fix issues before continuing.")
            sys.exit(1)

        r8 = p0_8(config, scenarios)
        (out_dir / "p0_8_netem.json").write_text(json.dumps(r8, indent=2))
        if not r8["ok"]:
            print("\n[STOP] P0.8 failed.")
            sys.exit(1)

        print("\n" + "=" * 60)
        print("AUTOMATED GATES PASSED (P0.1, P0.8)")
        print("=" * 60)
        print("\n⚠  PHASE 0 NOT YET COMPLETE. Remaining manual gates:")
        for sid, desc in [
            ("P0.2", "Smoke test (proids-edge-on-tee + tiny replay)"),
            ("P0.3", "Label check (NDJSON + request_id ↔ line)"),
            ("P0.4", "Policy assert (P, R, L runs)"),
            ("P0.5", "K calibration (K_low, K_high)"),
            ("P0.6", "Repeatability (3× at K_low)"),
            ("P0.7", "AUROC class separation"),
            ("P0.9", "Bandwidth + M2 (rate 1mbit, 256kbit)"),
            ("P0.10", "Fault behavior (H5, H6)"),
            ("P0.11", "Phase coverage"),
        ]:
            print(f"  - {sid}: {desc}")
        print("\nChạy từng bước: python3 phase0.py --step <P0.x>")
        print("Chi tiết: design §8 (Phase 0)")
        sys.exit(0)

    steps = {
        "P0.1": lambda: p0_1(config),
        "P0.2": lambda: p0_2(config),
        "P0.3": lambda: p0_3(config),
        "P0.4": lambda: p0_4(config),
        "P0.5": lambda: p0_5(config),
        "P0.6": lambda: p0_6(config),
        "P0.7": lambda: p0_7(config),
        "P0.8": lambda: p0_8(config, scenarios),
        "P0.9": lambda: p0_9(config),
        "P0.10": lambda: p0_10(config),
        "P0.11": lambda: p0_11(config, out_dir),
    }

    if step not in steps:
        print(f"ERROR: unknown step '{step}'. Valid: {sorted(steps)}",
              file=sys.stderr)
        sys.exit(1)

    result = steps[step]()
    out_path = out_dir / f"{step.lower().replace('.', '_')}.json"
    out_path.write_text(json.dumps(result, indent=2, default=str))
    print(f"\n[phase0] wrote {out_path}")

    if result.get("ok") is True:
        print(f"[phase0] {step}: PASS")
        sys.exit(0)
    elif result.get("ok") is False:
        print(f"[phase0] {step}: FAIL")
        sys.exit(1)
    else:
        print(f"[phase0] {step}: MANUAL")
        sys.exit(0)


if __name__ == "__main__":
    main()
