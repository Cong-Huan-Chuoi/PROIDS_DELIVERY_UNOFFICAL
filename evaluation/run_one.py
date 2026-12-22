#!/usr/bin/env python3
"""PRO-IDS single run driver (design v1.1 §7)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.netem import NetemManager, setup_ssh_control, run_sudo, run_local
from lib.faults import FaultManager
from lib.edge import EdgeController
from lib.replay import ReplayController
from lib.health import (snapshot_system, preflight_edge, preflight_cloud,
                         load_gate, write_json_atomic)
from lib.validity import run_all_validity
from lib.scheduler import Scheduler


def find_project_root() -> Path:
    here = Path(__file__).resolve().parent
    for p in [here, *here.parents]:
        if (p / "experiment.yaml").exists():
            return p
    raise FileNotFoundError("experiment.yaml not found")


def detect_iface(ip: str) -> str:
    r = run_local(f"ip -o -4 addr show | grep '{ip}' | awk '{{print $2}}'")
    ifaces = [x for x in r.stdout.strip().splitlines() if x.strip()]
    if not ifaces:
        raise RuntimeError(f"No interface with IP {ip}")
    return ifaces[0]


class RunContext:
    """Holds state for cleanup on error/signal."""
    def __init__(self):
        self.netem = None
        self.edge = None
        self.scheduler = None
        self.fault = None
        self.replay = None
        self.cleaned = False

    def cleanup(self):
        if self.cleaned:
            return
        self.cleaned = True
        print("[CLEANUP] Running cleanup...")
        # B8: kill replay FIRST (in case of Ctrl-C during replay)
        if self.replay:
            try:
                self.replay.kill()
                print("[CLEANUP] replay.kill executed")
            except Exception as e:
                print(f"[CLEANUP] replay.kill: {e}")
        # Stop scheduler
        if self.scheduler:
            try:
                self.scheduler.stop()
            except Exception as e:
                print(f"[CLEANUP] scheduler.stop: {e}")
        # Stop edge
        if self.edge:
            try:
                self.edge.stop(timeout_s=30)
            except Exception as e:
                print(f"[CLEANUP] edge.stop: {e}")
            try:
                self.edge.kill_session()
            except Exception as e:
                print(f"[CLEANUP] edge.kill_session: {e}")
        # Deactivate fault
        if self.fault:
            try:
                self.fault.deactivate()
            except Exception as e:
                print(f"[CLEANUP] fault.deactivate: {e}")
        # Reset netem
        if self.netem:
            try:
                self.netem.reset()
            except Exception as e:
                print(f"[CLEANUP] netem.reset: {e}")
        print("[CLEANUP] Done.")


def main():
    ap = argparse.ArgumentParser(description="PRO-IDS single run driver")
    ap.add_argument("--dataset", required=True, help="BEN|ATK1|ATK2")
    ap.add_argument("--scenario", required=True, help="A|B5|F3|...")
    ap.add_argument("--policy", required=True, help="P|R|L")
    ap.add_argument("--K", required=True, help="K_low|K_high or numeric")
    ap.add_argument("--rep", type=int, required=True)
    ap.add_argument("--suite-dir", required=True, help="Output suite dir")
    ap.add_argument("--netem-mode", default=None,
                    choices=["both", "edge_egress"])
    ap.add_argument("--run-id", default=None, help="Override run_id")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    root = find_project_root()
    config = yaml.safe_load((root / "experiment.yaml").read_text())
    scenarios = yaml.safe_load((root / "scenarios.yaml").read_text())

    # Resolve K
    K_config = config["load"]
    if args.K == "K_low":
        K_val = K_config["K_low"]
    elif args.K == "K_high":
        K_val = K_config["K_high"]
        if K_val == "auto":
            print("ERROR: K_high=auto chưa calibrated (P0.5). Set explicit value.",
                  file=sys.stderr)
            sys.exit(1)
    else:
        try:
            K_val = float(args.K)
        except ValueError:
            print(f"ERROR: K không hợp lệ: {args.K}", file=sys.stderr)
            sys.exit(1)

    # Resolve scenario/dataset/policy
    if args.scenario not in scenarios:
        print(f"ERROR: scenario '{args.scenario}' not in scenarios.yaml", file=sys.stderr)
        sys.exit(1)
    if args.dataset not in config["datasets"]:
        print(f"ERROR: dataset '{args.dataset}' not in config", file=sys.stderr)
        sys.exit(1)
    if args.policy not in config["policies"]:
        print(f"ERROR: policy '{args.policy}' not in config", file=sys.stderr)
        sys.exit(1)

    scenario_def = scenarios[args.scenario]
    dataset_def = config["datasets"][args.dataset]
    policy_env = dict(config["policies"][args.policy])

    # Run id
    K_slot = args.K if args.K in ("K_low", "K_high") else "Kc"
    run_id = args.run_id or f"0_{args.dataset}_{args.scenario}_{args.policy}_{K_slot}_r{args.rep}"

    # Suite run dir
    suite_dir = Path(args.suite_dir).expanduser().resolve()
    run_dir = suite_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    # A6c: create minimal meta early so early-exit failures get recorded
    meta = {
        "run_id": run_id,
        "dataset": args.dataset,
        "scenario": args.scenario,
        "policy": args.policy,
        "K": K_val,
        "K_slot": args.K,
        "rep": args.rep,
        "valid": False,
        "status": "in_progress",
        "started_utc": datetime.now(timezone.utc).isoformat(),
    }

    def _save_meta_early(status="aborted", error=None):
        meta["finished_utc"] = datetime.now(timezone.utc).isoformat()
        meta["status"] = status
        if error:
            meta["error"] = error
        if "t_start_epoch" in meta:
            meta["duration_s"] = time.time() - meta["t_start_epoch"]
        try:
            write_json_atomic(run_dir / "meta.json", meta)
        except Exception:
            pass

    # A6b: detect previous attempt, rotate files if invalid (avoid append bug)
    has_previous = any(
        (run_dir / f).exists()
        for f in ["meta.json", "netem_timeline.jsonl", "edge_output.log"]
    )
    if has_previous:
        prev_meta = {}
        if (run_dir / "meta.json").exists():
            try:
                prev_meta = json.loads((run_dir / "meta.json").read_text())
            except Exception:
                prev_meta = {}
        if prev_meta.get("valid") is True:
            print(f"[SKIP] {run_id} already valid=true, skipping")
            sys.exit(0)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        rotated = 0
        for fname in ["meta.json", "netem_timeline.jsonl", "fault_timeline.jsonl",
                      "edge_output.log", "replay_result.json", "validity.json",
                      "edge_ready.json", "edge_stop_result.json",
                      "netem_apply_phase0.json", "netem_verify_phase0.json",
                      "preflight_edge.json", "preflight_cloud.json",
                      "preflight_load.json", "teardown_netem.json",
                      "teardown_clean_check.json", "ping_baseline.json"]:
            p = run_dir / fname
            if p.exists():
                try:
                    p.rename(run_dir / f"{fname}.try.{ts}"); rotated += 1
                except OSError:
                    pass
        for subdir in ["derived", "edge"]:
            p = run_dir / subdir
            if p.exists():
                try:
                    p.rename(run_dir / f"{subdir}.try.{ts}"); rotated += 1
                except OSError:
                    pass
        print(f"[ROTATE] Previous attempt files → .try.{ts} ({rotated} files)")

    print(f"\n{'='*60}\nRUN: {run_id}\n{'='*60}")
    print(f"  dataset:  {args.dataset}")
    print(f"  scenario: {args.scenario}")
    print(f"  policy:   {args.policy}")
    print(f"  K:        {K_val}")
    print(f"  rep:      {args.rep}")
    print(f"  run_dir:  {run_dir}")

    # Resolve netem mode
    netem_mode = args.netem_mode or config["netem"]["mode"]

    # Interface detection
    edge_if = config["env"]["edge_data_if"]
    if edge_if == "auto":
        edge_if = detect_iface(config["env"]["edge_data_ip"])
    print(f"  edge_if:  {edge_if}")

    cloud_ip = config["env"]["cloud_data_ip"]
    cloud_port = config["env"]["cloud_port"]
    cloud_ssh = None
    cloud_if = None
    ssh_control_path = None

    pcap_path = Path(config["env"]["pcap_dir"]).expanduser() / dataset_def["pcap"]

    # Dry-run: print plan and exit BEFORE any external checks
    if args.dry_run:
        print(f"\n[DRY-RUN] Would run:")
        print(f"  netem_mode: {netem_mode}")
        pcap_status = "EXISTS" if pcap_path.exists() else "MISSING"
        print(f"  pcap: {pcap_path} ({pcap_status})")
        print(f"  edge_if: {edge_if}")
        if netem_mode == "both":
            print(f"  cloud_if: (auto-detect via SSH at runtime)")
        else:
            print(f"  cloud_if: N/A (edge_egress mode)")
        print(f"  policy_env: {policy_env}")
        print(f"  Note: SSH/sudo/netem/pcap-existence checks skipped in dry-run")
        sys.exit(0)

    # Actual checks: pcap exists
    if not pcap_path.exists():
        print(f"ERROR: pcap not found: {pcap_path}", file=sys.stderr)
        _save_meta_early("aborted", f"pcap_missing: {pcap_path}")
        sys.exit(1)

    # N4: try SSH to Cloud in BOTH modes (optional in edge_egress, mandatory in both)
    cloud_ssh = f"{config['env']['cloud_ctrl_user']}@{config['env']['cloud_ctrl_host']}"
    ssh_control_path = f"/tmp/proids-ssh-{os.getpid()}.sock"
    ssh_ok = False

    ssh_setup = setup_ssh_control(cloud_ssh, ssh_control_path)
    if ssh_setup["ok"]:
        ssh_ok = True
    elif netem_mode == "both":
        print(f"ERROR: SSH control setup failed (mode=both): {ssh_setup['error']}",
              file=sys.stderr)
        print("Hint: ssh-copy-id user@host", file=sys.stderr)
        _save_meta_early("aborted", f"ssh_control_failed: {ssh_setup['error']}")
        sys.exit(1)
    else:
        # N4: edge_egress — SSH optional; skip Cloud checks if unavailable
        print(f"[N4] SSH Cloud unavailable ({ssh_setup.get('error')}); "
              f"skipping Cloud qdisc check")
        cloud_ssh = None
        ssh_control_path = None

    # Detect cloud iface if SSH available
    if ssh_ok:
        from lib.netem import run_ssh
        r = run_ssh(cloud_ssh,
                    f"ip -o -4 addr show | grep '{cloud_ip}' | awk '{{print $2}}'",
                    control_path=ssh_control_path, timeout=10)
        cloud_if = r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
        if netem_mode == "both" and not cloud_if:
            print(f"ERROR: could not detect cloud iface on {cloud_ip}", file=sys.stderr)
            _save_meta_early("aborted", "cloud_iface_detect_failed")
            sys.exit(1)
        if cloud_if:
            print(f"  cloud_if: {cloud_if}")

    # ============================================================
    # Execute run
    # ============================================================

    ctx = RunContext()

    def signal_handler(signum, frame):
        print(f"\n[SIGNAL] Received {signum}, cleaning up...")
        ctx.cleanup()
        sys.exit(130)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    t_start = time.time()

    meta.update({
        "netem_mode": netem_mode,
        "t_start_epoch": t_start,
        "edge_if": edge_if,
        "cloud_if": cloud_if,
        "pcap": str(pcap_path),
    })

    try:
        # ------------------------------------------------------------
        # STEP 1: Preflight
        # ------------------------------------------------------------
        print("\n[STEP 1] Preflight...")
        pre_edge = preflight_edge()
        write_json_atomic(run_dir / "preflight_edge.json", pre_edge)
        if not pre_edge["ok"]:
            print(f"ERROR: Edge preflight: {pre_edge['issues']}", file=sys.stderr)
            _save_meta_early("aborted", "edge_preflight_failed")
            sys.exit(1)

        # Minor: record loadavg_start in meta
        meta["loadavg_start"] = pre_edge.get("loadavg_1min")

        # M1: H6 needs stress-ng sudo
        if scenario_def.get("fault") == "H6" and not pre_edge.get("stress_ng_sudo_ok", False):
            print("ERROR: scenario H6 requires stress-ng with sudo NOPASSWD",
                  file=sys.stderr)
            print("  Fix: add /usr/bin/stress-ng to sudoers, or use NOPASSWD: ALL",
                  file=sys.stderr)
            _save_meta_early("aborted", "h6_stress_ng_sudo_missing")
            sys.exit(1)

        pre_cloud = preflight_cloud(
            cloud_ssh, ssh_control_path, cloud_ip, cloud_port,
            cloud_if=cloud_if,
        )
        write_json_atomic(run_dir / "preflight_cloud.json", pre_cloud)
        if not pre_cloud["ok"]:
            # N4: leftover qdisc on Cloud is BLOCKING regardless of mode
            qdisc_issues = [i for i in pre_cloud["issues"] if "qdisc" in i.lower()]
            if qdisc_issues:
                print(f"ERROR: Cloud has leftover qdisc (would corrupt baseline): "
                      f"{qdisc_issues}", file=sys.stderr)
                if cloud_if:
                    print(f"  Fix: ssh {cloud_ssh} 'sudo -n tc qdisc del dev {cloud_if} root'",
                          file=sys.stderr)
                _save_meta_early("aborted", "cloud_qdisc_leftover")
                sys.exit(1)
            if netem_mode == "both":
                print(f"ERROR: Cloud preflight (mode=both): {pre_cloud['issues']}",
                      file=sys.stderr)
                _save_meta_early("aborted", "cloud_preflight_failed")
                sys.exit(1)
            else:
                print(f"WARN: Cloud preflight issues (non-blocking edge_egress): "
                      f"{pre_cloud['issues']}")

        load_result = load_gate(config)
        write_json_atomic(run_dir / "preflight_load.json", load_result)
        if not load_result["ok"]:
            print(f"ERROR: Load gate failed: {load_result}", file=sys.stderr)
            sys.exit(1)

        # ------------------------------------------------------------
        # STEP 2: Cooldown
        # ------------------------------------------------------------
        print(f"\n[STEP 2] Cooldown {config['timing']['cooldown_s']}s...")
        time.sleep(config["timing"]["cooldown_s"])

        # ------------------------------------------------------------
        # STEP 3: Apply phase 0 netem + verify
        # ------------------------------------------------------------
        # N3: slice pcap — mandatory when slice_s set (fail if scapy missing)
        slice_s = dataset_def.get("slice_s")
        pcap_was_sliced = False
        if slice_s:
            try:
                from lib.pcap import slice_pcap_by_time
            except ImportError as e:
                print(f"ERROR: scapy required for pcap slicing (slice_s={slice_s}): {e}",
                      file=sys.stderr)
                print("  Fix: pip install scapy", file=sys.stderr)
                _save_meta_early("aborted", "scapy_missing")
                sys.exit(1)

            sliced_path = run_dir / f"pcap_sliced_{int(slice_s)}s.pcap"
            slice_result = slice_pcap_by_time(pcap_path, sliced_path, float(slice_s))
            write_json_atomic(run_dir / "pcap_slice.json", slice_result)
            if slice_result.get("ok"):
                orig_path = pcap_path
                pcap_path = sliced_path
                pcap_was_sliced = True
                print(f"[B9] Sliced pcap {orig_path.name} → {pcap_path.name} "
                      f"({slice_result['n_written']} pkts, {slice_result['duration_s']:.1f}s)")
            else:
                print(f"ERROR: slice failed: {slice_result.get('error')}", file=sys.stderr)
                _save_meta_early("aborted", f"slice_failed: {slice_result.get('error')}")
                sys.exit(1)

        meta["pcap_sliced"] = pcap_was_sliced

        print("\n[STEP 3] Apply netem phase 0...")
        netem = NetemManager(
            mode=netem_mode,
            edge_if=edge_if,
            cloud_if=cloud_if,
            cloud_ssh=cloud_ssh,
            ssh_control_path=ssh_control_path,
            cloud_ip=cloud_ip,
            loss_basis=config["netem"]["loss_basis"],
            jitter_split=config["netem"]["jitter_split"],
            log_path=run_dir / "netem_timeline.jsonl",
            skew_max_ms=config["gates"]["netem_skew_max_ms"],
            use_netem_rate=bool(config["netem"].get("use_netem_rate", False)),
        )
        ctx.netem = netem

        # Baseline ping (no netem)
        baseline = netem.ping_baseline(count=50)
        write_json_atomic(run_dir / "ping_baseline.json", baseline)

        # Apply phase 0
        phase0 = scenario_def["phases"][0]
        apply_result = netem.apply(phase0, action="replace")
        write_json_atomic(run_dir / "netem_apply_phase0.json", apply_result)

        if not apply_result.get("skew_ok", True):
            print(f"WARN: netem skew {apply_result.get('skew_ms'):.1f}ms exceeds limit")

        # Verify (B1: baseline + full check; block replay if fail)
        verify_result = netem.verify(
            phase0, ping_count=100,
            baseline_ms=baseline.get("median_ms"),
            rtt_tol_frac=config["gates"]["netem_rtt_tol_frac"],
            rtt_tol_ms_min=config["gates"]["netem_rtt_tol_ms_min"],
            loss_tol_abs=config["gates"]["netem_loss_tol_abs"],
        )
        write_json_atomic(run_dir / "netem_verify_phase0.json", verify_result)
        if not verify_result.get("passed", True):
            print(f"ERROR: netem verify failed: {verify_result.get('issues')}",
                  file=sys.stderr)
            print("  Design §6.5: sai dung sai → run invalid, không replay",
                  file=sys.stderr)
            meta["valid"] = False
            meta["error"] = "netem_verify_failed"
            meta["status"] = "aborted_verify"
            meta["finished_utc"] = datetime.now(timezone.utc).isoformat()
            meta["duration_s"] = time.time() - t_start
            write_json_atomic(run_dir / "meta.json", meta)
            sys.exit(1)

        # ------------------------------------------------------------
        # STEP 4: Start Edge
        # ------------------------------------------------------------
        print("\n[STEP 4] Start Edge...")
        edge = EdgeController(
            project_root=config["env"]["project_root"],
            edge_on_cmd=config["env"]["edge_on_cmd"],
            edge_off_cmd=config["env"]["edge_off_cmd"],
            policy_env=policy_env,
            log_dir=run_dir,
            tmux_session=f"proids_{run_id}",
        )
        ctx.edge = edge

        start_result = edge.start()
        if not start_result["ok"]:
            print(f"ERROR: Edge start: {start_result['error']}", file=sys.stderr)
            sys.exit(1)

        ready_result = edge.wait_ready(timeout_s=120)
        write_json_atomic(run_dir / "edge_ready.json", ready_result)
        if not ready_result["ok"]:
            print(f"ERROR: Edge READY timeout: {ready_result.get('error')}",
                  file=sys.stderr)
            sys.exit(1)

        edge_log_dir = ready_result.get("log_dir")
        print(f"  Edge log dir: {edge_log_dir}")

        # ------------------------------------------------------------
        # STEP 5: Settle
        # ------------------------------------------------------------
        print(f"\n[STEP 5] Settle {config['timing']['settle_s']}s...")
        time.sleep(config["timing"]["settle_s"])

        # Find m2_monitoring.jsonl
        m2_log = None
        if edge_log_dir:
            m2_path = Path(edge_log_dir) / "m5" / "m2" / "m2_monitoring.jsonl"
            if m2_path.exists():
                m2_log = m2_path
                print(f"  M2 log: {m2_log}")
        if not m2_log:
            # Try to find it
            if edge_log_dir:
                candidates = list(Path(edge_log_dir).rglob("m2_monitoring.jsonl"))
                if candidates:
                    m2_log = candidates[0]
                    print(f"  M2 log (found): {m2_log}")

        # ------------------------------------------------------------
        # STEP 6: Scheduler + Replay
        # ------------------------------------------------------------
        print("\n[STEP 6] Start scheduler + replay...")

        # Fault config
        fault_id = scenario_def.get("fault")
        fault_mgr = None
        if fault_id:
            fault_cfg = config["faults"].get(fault_id, {})
            # Enrich scenario with fault_cfg
            scenario_with_fault = dict(scenario_def)
            scenario_with_fault["fault_cfg"] = fault_cfg
            fault_mgr = FaultManager(
                fault_id=fault_id,
                config=fault_cfg,
                cloud_ip=cloud_ip,
                cloud_port=cloud_port,
                cloud_ssh=cloud_ssh,
                ssh_control_path=ssh_control_path,
                log_path=run_dir / "fault_timeline.jsonl",
            )
            ctx.fault = fault_mgr
        else:
            scenario_with_fault = scenario_def

        scenario_needs_scheduler = (
            any(p.get("t_s", 0) > 0 for p in scenario_def.get("phases", []))
            or scenario_def.get("fault") is not None
        )
        if m2_log:
            # B9-fix: start scheduler in both static and dynamic. Static will
            # attempt best-effort anchor (30s) then exit without failing.
            # This preserves anchor_set event if available (used by windows.py).
            scheduler = Scheduler(
                scenario=scenario_with_fault,
                scenario_id=args.scenario,
                netem_mgr=netem,
                fault_mgr=fault_mgr,
                m2_log_path=m2_log,
                log_dir=run_dir,
                anchor_config=config["timing"],
                timeline_path=run_dir / "netem_timeline.jsonl",
                fault_timeline_path=run_dir / "fault_timeline.jsonl",
            )
            scheduler.start()
            ctx.scheduler = scheduler
        elif scenario_needs_scheduler:
            print("ERROR: M2 log not found but scenario has dynamic phases/fault. "
                  "Cannot anchor scheduler.", file=sys.stderr)
            _save_meta_early("aborted", "m2_log_missing_for_dynamic")
            sys.exit(1)
        else:
            print("INFO: M2 log not found; static scenario, no scheduler needed")

        # Replay — B9: timeout computed from slice_s / K + margin
        slice_s_for_timeout = float(dataset_def.get("slice_s", 300))
        margin_s = float(config["timing"].get("replay_timeout_margin_s", 120))
        replay_timeout_s = (slice_s_for_timeout / max(float(K_val), 1.0)) * 1.5 + margin_s
        print(f"[REPLAY] timeout_s = {replay_timeout_s:.0f}s "
              f"(slice={slice_s_for_timeout}s / K={K_val} * 1.5 + {margin_s}s)")

        replay = ReplayController(
            pcap_path=pcap_path,
            K=K_val,
            netns=config["env"]["netns"],
            gen_if=config["env"]["gen_if"],
            timeout_s=replay_timeout_s,
        )
        preflight_r = replay.preflight()
        if not preflight_r["ok"]:
            print(f"ERROR: Replay preflight: {preflight_r['issues']}", file=sys.stderr)
            sys.exit(1)

        # B8: replay polling with log file (no pipe deadlock) + timeout + ctx.replay
        ctx.replay = replay  # enable cleanup to kill on Ctrl-C
        replay_log_path = run_dir / "replay.log"
        replay_info = replay.start(log_path=replay_log_path)
        meta["t_replay_start_mono"] = replay_info["t_start"]
        print(f"[REPLAY] Started tcpreplay at t={replay_info['t_start']:.2f} "
              f"(log: {replay_log_path})")

        # B8: poll loop with scheduler-fail + timeout guard
        replay_timeout_s = replay.timeout_s
        scheduler_failed_during_replay = False
        replay_timed_out = False
        while replay_info["proc"].poll() is None:
            elapsed = time.monotonic() - replay_info["t_start"]
            if elapsed > replay_timeout_s:
                print(f"ERROR: tcpreplay timeout at {elapsed:.1f}s", file=sys.stderr)
                replay.kill()
                try:
                    replay_info["proc"].kill()
                except Exception:
                    pass
                replay_timed_out = True
                break
            if ctx.scheduler and getattr(ctx.scheduler, "failed", False):
                err = getattr(ctx.scheduler, "failed_error", "unknown")
                print(f"ERROR: scheduler failed during replay at t={elapsed:.1f}s: {err}",
                      file=sys.stderr)
                kill_res = replay.kill()
                try:
                    replay_info["proc"].kill()
                except Exception:
                    pass
                print(f"  Killed tcpreplay: {kill_res}", file=sys.stderr)
                scheduler_failed_during_replay = True
                break
            time.sleep(1.0)

        # Short wait after kill (should return immediately)
        replay_result = replay.wait(replay_info["proc"], timeout=60,
                                     log_path=replay_log_path)
        replay_result["scheduler_failed_during_replay"] = scheduler_failed_during_replay
        replay_result["replay_timed_out"] = replay_timed_out
        write_json_atomic(run_dir / "replay_result.json", replay_result)

        if scheduler_failed_during_replay:
            meta["scheduler_failed"] = True
            meta["scheduler_error"] = getattr(ctx.scheduler, "failed_error", "unknown")
            print("ERROR: replay aborted due to scheduler failure", file=sys.stderr)
        elif replay_timed_out:
            print(f"ERROR: replay timed out after {replay_timeout_s}s", file=sys.stderr)
            _save_meta_early("aborted", "replay_timeout")
            sys.exit(1)
        elif not replay_result["ok"]:
            print(f"ERROR: Replay failed: {replay_result}", file=sys.stderr)
            _save_meta_early("aborted", f"replay_failed: {replay_result.get('error', 'unknown')}")
            sys.exit(1)

        # ------------------------------------------------------------
        # STEP 7: Post-wait + Stop Edge
        # ------------------------------------------------------------
        # M2-fix: join scheduler thread, KEEP REFERENCE to inspect .failed
        sched_failed = bool(meta.get("scheduler_failed", False))
        sched_failed_error = meta.get("scheduler_error")

        if ctx.scheduler and ctx.scheduler.thread:
            max_t_s = max((ph.get("t_s", 0) for ph in scenario_def["phases"]), default=0)
            if fault_id:
                fc = config["faults"][fault_id]
                max_t_s = max(max_t_s, fc.get("pre_s", 0) + fc.get("fault_s", 0))
            print(f"\n[STEP 7] Joining scheduler thread (max {max_t_s}s + safety)...")
            sched = ctx.scheduler  # keep reference before clearing
            sched.thread.join(timeout=max_t_s + 300)
            if sched.thread.is_alive():
                print("  WARN: scheduler still running; forcing stop")
                sched.stop()
            ctx.scheduler = None
            print("  Scheduler thread joined")

            # M2-fix: check sched.failed AFTER join (was dead code before)
            if getattr(sched, "failed", False):
                sched_failed = True
                sched_failed_error = getattr(sched, "failed_error", "unknown")
                meta["scheduler_failed"] = True
                meta["scheduler_error"] = sched_failed_error
                print(f"ERROR: scheduler failed: {sched_failed_error}", file=sys.stderr)

        # Post-wait (skip if scheduler failed)
        if sched_failed:
            print(f"[STEP 7] Skipping post-wait (scheduler failed: {sched_failed_error})")
        else:
            print(f"[STEP 7] Post-wait {config['timing']['post_wait_s']}s...")
            deadline = time.monotonic() + config["timing"]["post_wait_s"]
            while time.monotonic() < deadline:
                time.sleep(1.0)

        # Stop edge
        print("[STEP 7] Stop Edge...")
        stop_result = edge.stop(timeout_s=config["timing"]["edge_off_timeout_s"])
        write_json_atomic(run_dir / "edge_stop_result.json", stop_result)
        ctx.edge = None
        edge.kill_session()

        # ------------------------------------------------------------
        # STEP 8: Teardown
        # ------------------------------------------------------------
        print("\n[STEP 8] Teardown...")
        netem_cleanup = netem.reset()
        write_json_atomic(run_dir / "teardown_netem.json", netem_cleanup)

        if fault_mgr:
            try:
                fault_mgr.deactivate()
            except Exception:
                pass

        clean_check = netem.is_clean()
        write_json_atomic(run_dir / "teardown_clean_check.json", clean_check)
        # B8: assert clean after teardown
        if not clean_check.get("clean", True):
            print(f"WARN: teardown not clean: {clean_check.get('issues')}",
                  file=sys.stderr)
            meta["teardown_clean"] = False
            meta["teardown_issues"] = clean_check.get("issues", [])
        else:
            meta["teardown_clean"] = True

        # Copy edge logs to run_dir
        if edge_log_dir and Path(edge_log_dir).exists():
            edge_log_dst = run_dir / "edge"
            if edge_log_dst.exists():
                shutil.rmtree(edge_log_dst)
            shutil.copytree(edge_log_dir, edge_log_dst)
            print(f"  Copied edge logs to {edge_log_dst}")

            # Load m5_summary
            m5_summary_path = edge_log_dst / "m5" / "m5_summary.json"
            if m5_summary_path.exists():
                m5_summary = json.loads(m5_summary_path.read_text())
            else:
                m5_summary = {}
        else:
            m5_summary = {}

        # STEP 8b: Derived files (windows.csv + labelled requests)
        derived_dir = run_dir / "derived"
        derived_dir.mkdir(exist_ok=True)
        try:
            from lib.windows import generate_windows_csv
            req_csv = run_dir / "edge" / "m5" / "m5_requests.csv"
            if req_csv.exists():
                win_res = generate_windows_csv(
                    requests_csv=req_csv,
                    timeline_jsonl=run_dir / "netem_timeline.jsonl",
                    out_csv=derived_dir / "windows.csv",
                    anchor_mono=meta.get("t_replay_start_mono"),
                    window_s=config["analysis"]["window_s"],
                    hop_s=config["analysis"]["hop_s"],
                    min_n=config["analysis"]["min_n_per_window"],
                )
                write_json_atomic(derived_dir / "windows_meta.json", win_res)
                print(f"[DERIVED] windows.csv: {win_res.get('n_windows', 0)} "
                      f"windows (anchor={win_res.get('anchor_source', '?')})")
        except Exception as e:
            print(f"[DERIVED] WARN windows.csv: {e}")

        try:
            from analysis.join_labels import join_labels
            ndjson = run_dir / "edge" / "flows.ndjson"
            req_csv = run_dir / "edge" / "m5" / "m5_requests.csv"
            if ndjson.exists() and req_csv.exists():
                label_mode = dataset_def.get("label_mode", "file")
                kwargs = {}
                if label_mode == "file":
                    kwargs["slice_label"] = dataset_def.get("label")
                elif label_mode == "attacker_ip":
                    ips = dataset_def.get("attacker_ips") or []
                    kwargs["attacker_ips"] = set(ips) if ips else None
                elif label_mode == "table":
                    tbl = dataset_def.get("table")
                    kwargs["table_path"] = Path(tbl).expanduser() if tbl else None
                jl = join_labels(
                    ndjson_path=ndjson,
                    requests_csv=req_csv,
                    label_mode=label_mode,
                    **kwargs,
                )
                jl["df"].to_csv(derived_dir / "requests_labelled.csv", index=False)
                write_json_atomic(derived_dir / "join_labels_meta.json", {
                    "label_coverage": jl["label_coverage"],
                    "n_matched": jl["n_matched"],
                    "n_requests": jl["n_requests"],
                    "n_ndjson": jl["n_ndjson"],
                })
                print(f"[DERIVED] requests_labelled.csv: coverage="
                      f"{jl['label_coverage']:.3f} ({jl['n_matched']}/{jl['n_requests']})")
        except Exception as e:
            print(f"[DERIVED] WARN join_labels: {e}")

        # Validity checks
        timeline = []
        timeline_file = run_dir / "netem_timeline.jsonl"
        if timeline_file.exists():
            for line in timeline_file.read_text().splitlines():
                try:
                    timeline.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

        fault_timeline = []
        fault_tl_file = run_dir / "fault_timeline.jsonl"
        if fault_tl_file.exists():
            for line in fault_tl_file.read_text().splitlines():
                try:
                    fault_timeline.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

        validity = run_all_validity(
            replay_result=replay_result,
            edge_stop_result=stop_result,
            m5_summary=m5_summary,
            m5_dir=run_dir / "edge" / "m5" if edge_log_dir else run_dir,
            log_dir=run_dir / "edge" if edge_log_dir else run_dir,
            netem_verify=verify_result,
            netem_timeline=timeline,
            expected_policy=args.policy,
            config=config,
            scenario_def=scenario_def,
            fault_timeline=fault_timeline,
        )
        write_json_atomic(run_dir / "validity.json", validity)

        # Meta
        meta["finished_utc"] = datetime.now(timezone.utc).isoformat()
        meta["duration_s"] = time.time() - t_start
        meta["valid"] = validity["valid"]
        meta["failed_codes"] = validity["failed_codes"]
        write_json_atomic(run_dir / "meta.json", meta)

        # Summary
        print(f"\n{'='*60}\nRUN COMPLETE\n{'='*60}")
        print(f"  Duration: {meta['duration_s']:.1f}s")
        print(f"  Valid:    {validity['valid']}")
        if validity["failed_codes"]:
            print(f"  Failed:   {validity['failed_codes']}")

        # Exit code
        sys.exit(0 if validity["valid"] else 1)

    except Exception as e:
        print(f"\n[ERROR] {type(e).__name__}: {e}", file=sys.stderr)
        ctx.cleanup()
        meta["finished_utc"] = datetime.now(timezone.utc).isoformat()
        meta["duration_s"] = time.time() - t_start
        meta["valid"] = False
        meta["error"] = str(e)
        write_json_atomic(run_dir / "meta.json", meta)
        sys.exit(1)

    finally:
        ctx.cleanup()
        # Minor: close SSH ControlMaster (avoid leaking /tmp sockets)
        try:
            if cloud_ssh and ssh_control_path:
                subprocess.run(
                    ["ssh", "-O", "exit",
                     "-o", f"ControlPath={ssh_control_path}", cloud_ssh],
                    capture_output=True, timeout=5,
                )
        except Exception:
            pass
        # A6c: ensure meta.json exists even on early exit (sys.exit / SIGINT)
        try:
            if not (run_dir / "meta.json").exists():
                meta["finished_utc"] = datetime.now(timezone.utc).isoformat()
                meta["duration_s"] = time.time() - t_start
                meta.setdefault("valid", False)
                meta.setdefault("status", "aborted_early")
                write_json_atomic(run_dir / "meta.json", meta)
        except Exception:
            pass


if __name__ == "__main__":
    main()
