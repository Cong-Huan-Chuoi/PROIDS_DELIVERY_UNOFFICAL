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
        self.cleaned = False

    def cleanup(self):
        if self.cleaned:
            return
        self.cleaned = True
        print("[CLEANUP] Running cleanup...")
        # Stop scheduler first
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
        sys.exit(1)

    # Detect cloud iface if mode both
    if netem_mode == "both":
        cloud_ssh = f"{config['env']['cloud_ctrl_user']}@{config['env']['cloud_ctrl_host']}"
        ssh_control_path = f"/tmp/proids-ssh-{os.getpid()}.sock"
        from lib.netem import run_ssh
        r = run_ssh(cloud_ssh,
                    f"ip -o -4 addr show | grep '{cloud_ip}' | awk '{{print $2}}'",
                    control_path=ssh_control_path, timeout=10)
        cloud_if = r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
        if not cloud_if:
            print(f"ERROR: could not detect cloud iface on {cloud_ip}", file=sys.stderr)
            print(f"Hint: setup SSH key first: ssh-copy-id {cloud_ssh}", file=sys.stderr)
            sys.exit(1)
        print(f"  cloud_if: {cloud_if}")

    # Setup SSH control master (if needed)
    if cloud_ssh:
        r = setup_ssh_control(cloud_ssh, ssh_control_path)
        if not r["ok"]:
            print(f"ERROR: SSH control setup failed: {r['error']}", file=sys.stderr)
            print("Hint: ssh-copy-id user@host, hoặc thêm key vào ~/.ssh/authorized_keys",
                  file=sys.stderr)
            sys.exit(1)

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
    start_utc = datetime.now(timezone.utc).isoformat()

    meta = {
        "run_id": run_id,
        "dataset": args.dataset,
        "scenario": args.scenario,
        "policy": args.policy,
        "K": K_val,
        "K_slot": args.K,
        "rep": args.rep,
        "netem_mode": netem_mode,
        "started_utc": start_utc,
        "t_start_epoch": t_start,
        "edge_if": edge_if,
        "cloud_if": cloud_if,
        "pcap": str(pcap_path),
    }

    try:
        # ------------------------------------------------------------
        # STEP 1: Preflight
        # ------------------------------------------------------------
        print("\n[STEP 1] Preflight...")
        pre_edge = preflight_edge()
        write_json_atomic(run_dir / "preflight_edge.json", pre_edge)
        if not pre_edge["ok"]:
            print(f"ERROR: Edge preflight: {pre_edge['issues']}", file=sys.stderr)
            sys.exit(1)

        pre_cloud = preflight_cloud(
            cloud_ssh, ssh_control_path, cloud_ip, cloud_port,
        )
        write_json_atomic(run_dir / "preflight_cloud.json", pre_cloud)
        if not pre_cloud["ok"]:
            print(f"WARN: Cloud preflight issues: {pre_cloud['issues']}")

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

        # Verify
        verify_result = netem.verify(phase0, ping_count=100)
        write_json_atomic(run_dir / "netem_verify_phase0.json", verify_result)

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

        if m2_log:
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
        else:
            print("WARN: M2 log not found, scheduler disabled")

        # Replay
        replay = ReplayController(
            pcap_path=pcap_path,
            K=K_val,
            netns=config["env"]["netns"],
            gen_if=config["env"]["gen_if"],
        )
        preflight_r = replay.preflight()
        if not preflight_r["ok"]:
            print(f"ERROR: Replay preflight: {preflight_r['issues']}", file=sys.stderr)
            sys.exit(1)

        replay_result = replay.run()
        write_json_atomic(run_dir / "replay_result.json", replay_result)
        if not replay_result["ok"]:
            print(f"ERROR: Replay failed: {replay_result}", file=sys.stderr)
            sys.exit(1)

        # ------------------------------------------------------------
        # STEP 7: Post-wait + Stop Edge
        # ------------------------------------------------------------
        print(f"\n[STEP 7] Post-wait {config['timing']['post_wait_s']}s...")
        # Wait for scheduler to finish all events (if any)
        # Compute total scenario time
        max_t_s = max(ph.get("t_s", 0) for ph in scenario_def["phases"])
        if fault_id:
            fc = config["faults"][fault_id]
            max_t_s = max(max_t_s, fc.get("pre_s", 0) + fc.get("fault_s", 0))
        # Add post_wait
        total_wait = max(max_t_s, config["timing"]["post_wait_s"])
        print(f"  Waiting {total_wait}s (max_t_s={max_t_s}, post_wait={config['timing']['post_wait_s']})...")

        # Sleep in chunks so we can respond to signals
        deadline = time.monotonic() + total_wait
        while time.monotonic() < deadline:
            time.sleep(1.0)

        # Stop scheduler
        if ctx.scheduler:
            ctx.scheduler.stop()
            ctx.scheduler = None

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

        # Validity checks
        timeline = []
        timeline_file = run_dir / "netem_timeline.jsonl"
        if timeline_file.exists():
            for line in timeline_file.read_text().splitlines():
                try:
                    timeline.append(json.loads(line))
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


if __name__ == "__main__":
    main()
