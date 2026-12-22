"""Run validity checks V1-V8 and warnings W1-W5 (design v1.1 §7.1)."""

from __future__ import annotations

import json
import re
from pathlib import Path


def check_v1_replay(replay_result: dict) -> dict:
    return {"passed": bool(replay_result.get("ok")),
            "detail": f"tcpreplay returncode={replay_result.get('returncode')}"}


def check_v2_pipeline(edge_stop_result: dict) -> dict:
    return {"passed": bool(edge_stop_result.get("ok")),
            "detail": edge_stop_result.get("status", "unknown")}


def check_v3_accounting(m5_summary: dict) -> dict:
    acct = m5_summary.get("accounting_checks", {})
    metrics = m5_summary.get("metrics_valid")
    ok = acct.get("passed", False) and metrics is True
    return {"passed": ok,
            "detail": f"accounting={acct.get('passed')}, metrics_valid={metrics}"}


def check_v4_pcap_drop(log_dir: Path, config: dict) -> dict:
    """Parse cicflowmeter.log for `[PCAP] stats_rc=0 recv=R drop=D`."""
    log_file = log_dir / "cicflowmeter.log"
    if not log_file.exists():
        return {"passed": False, "detail": "cicflowmeter.log not found"}

    content = log_file.read_text(errors="ignore")
    m = re.search(r"\[PCAP\]\s+stats_rc=\d+\s+recv=(\d+)\s+drop=(\d+)", content)
    if not m:
        return {"passed": False, "detail": "no [PCAP] stats line found"}

    recv = int(m.group(1))
    drop = int(m.group(2))
    if recv == 0:
        return {"passed": False, "detail": "recv=0"}

    drop_ratio = drop / recv
    limit = config["gates"]["pcap_drop_max"]
    return {"passed": drop_ratio <= limit,
            "detail": f"drop={drop}/{recv}={drop_ratio:.4f} (limit={limit})"}


def check_v5_policy(m5_dir: Path, expected_policy: str, config: dict) -> dict:
    """Check policy_runtime matches expected policy in >=99% of decisions."""
    decisions_file = m5_dir / "m4_decisions.jsonl"
    if not decisions_file.exists():
        return {"passed": False, "detail": "m4_decisions.jsonl not found"}

    expected = {
        "P": ("auto", {"risk", "latency"}),
        "R": ("risk_only", {"risk"}),
        "L": ("latency_only", {"latency"}),
    }
    if expected_policy not in expected:
        return {"passed": False, "detail": f"unknown policy {expected_policy}"}
    exp_mode, exp_invoked = expected[expected_policy]

    total = 0
    matching = 0
    for line in decisions_file.read_text(errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Only count non-early-reject
        reason = d.get("reason", "")
        if "expired" in reason or "no_route" in reason:
            continue
        total += 1
        pr = d.get("decision_context", {}).get("policy_runtime", {})
        mode = pr.get("decision_mode")
        invoked = set(pr.get("predictors_invoked", []))
        if mode == exp_mode and invoked == exp_invoked:
            matching += 1

    if total == 0:
        return {"passed": False, "detail": "no non-reject decisions"}

    ratio = matching / total
    return {"passed": ratio >= 0.99,
            "detail": f"matched {matching}/{total} ({ratio:.3f}); "
                      f"expected mode={exp_mode}, invoked={sorted(exp_invoked)}"}


def check_v6_netem(netem_verify: dict, netem_timeline: list[dict],
                    config: dict, scenario_def: dict | None = None,
                    fault_timeline: list[dict] | None = None) -> dict:
    """Check netem verify passed and all transitions on time (skew within tolerance)."""
    issues = []

    # B1: use verify.passed if present (new verify), else fallback one-sided
    if "passed" in netem_verify and "issues" in netem_verify:
        if not netem_verify["passed"]:
            issues.extend(netem_verify["issues"])
    else:
        exp_delay = netem_verify.get("expected_delay_ms", 0)
        obs_med = netem_verify.get("observed_median_ms")
        if exp_delay > 0 and obs_med is not None:
            tol = max(config["gates"]["netem_rtt_tol_frac"] * exp_delay,
                      config["gates"]["netem_rtt_tol_ms_min"])
            if obs_med < exp_delay - tol:
                issues.append(f"RTT {obs_med:.1f}ms < expected {exp_delay:.1f}ms - tol {tol:.1f}ms")

    # Skew check (mode both)
    for entry in netem_timeline:
        skew = entry.get("skew_ms")
        if skew is not None and skew > config["gates"]["netem_skew_max_ms"]:
            issues.append(f"skew {skew:.1f}ms > max {config['gates']['netem_skew_max_ms']}")

    # N2: verify all tc commands succeeded (returncode == 0)
    for entry in netem_timeline:
        if entry.get("event") not in ("netem_change", "netem_apply"):
            continue
        records = entry.get("records") or {}
        if not records:
            issues.append(f"netem_change has no records")
            continue
        # M3: use timeline mode; fall back to config.netem.mode
        entry_mode = entry.get("mode") or (config.get("netem") or {}).get("mode", "edge_egress")
        expected_sides = ["edge", "cloud"] if entry_mode == "both" else ["edge"]
        missing = set(expected_sides) - set(records.keys())
        if missing:
            issues.append(f"netem_change missing sides: {missing}")
            continue
        for side, cmds in records.items():
            for cmd in (cmds or []):
                if cmd.get("returncode") != 0:
                    issues.append(
                        f"tc {side} failed: `{(cmd.get('cmd') or '')[:50]}` "
                        f"rc={cmd.get('returncode')}"
                    )

    # A2 fix: check event counts vs scenario expectation
    if scenario_def is not None:
        phases = scenario_def.get("phases", [])
        expected_changes = len([p for p in phases if p.get("t_s", 0) > 0])
        actual_changes = len([e for e in netem_timeline
                              if e.get("event") == "netem_change"])
        anchor_present = any(e.get("event") == "anchor_set" for e in netem_timeline)

        if expected_changes > 0 and not anchor_present:
            issues.append(f"anchor_set missing (scheduler failed to anchor; "
                         f"expected {expected_changes} netem_change)")
        if actual_changes != expected_changes:
            issues.append(f"netem_change count {actual_changes} != expected {expected_changes}")

        # M2: scheduler_error events → surface as V6 failure
        for entry in netem_timeline:
            if entry.get("event") == "scheduler_error":
                issues.append(
                    f"scheduler_error at t_s={entry.get('t_s_relative')}: "
                    f"{entry.get('error', 'unknown')}"
                )

        fault_id = scenario_def.get("fault")
        if fault_id is not None:
            ft = fault_timeline or []
            n_act = len([e for e in ft if e.get("event") == "fault_activate"])
            n_deact = len([e for e in ft if e.get("event") == "fault_deactivate"])
            if n_act < 1 or n_deact < 1:
                issues.append(f"fault events incomplete: act={n_act} deact={n_deact}")
            # N2: check fault returncodes
            for e in ft:
                res = e.get("result") or {}
                if res.get("returncode") not in (0, None):
                    issues.append(f"fault {e.get('event')} rc={res.get('returncode')}")

    return {"passed": len(issues) == 0,
            "detail": "OK" if not issues else "; ".join(issues[:3]),
            "all_issues": issues}


def check_v7_requests(m5_summary: dict, config: dict) -> dict:
    offered = m5_summary.get("offered_requests", 0)
    limit = config["gates"]["min_requests_per_run"]
    return {"passed": offered >= limit,
            "detail": f"offered={offered} (min={limit})"}


def check_v8_cloud_outstanding(m5_summary: dict) -> dict:
    # From m5_summary.network_statistics or top-level
    m2 = m5_summary.get("m2", {})
    out = m2.get("cloud_outstanding", 0)
    ns = m5_summary.get("network_statistics", {})
    out = out or ns.get("cloud_outstanding_at_end", 0)
    return {"passed": out == 0, "detail": f"cloud_outstanding_at_end={out}"}


def run_all_validity(
    replay_result: dict, edge_stop_result: dict,
    m5_summary: dict, m5_dir: Path, log_dir: Path,
    netem_verify: dict, netem_timeline: list[dict],
    expected_policy: str, config: dict,
    scenario_def: dict | None = None,
    fault_timeline: list[dict] | None = None,
) -> dict:
    """Run V1-V8 checks. Returns {valid, checks, failed_codes}."""
    checks = {
        "V1_replay": check_v1_replay(replay_result),
        "V2_pipeline": check_v2_pipeline(edge_stop_result),
        "V3_accounting": check_v3_accounting(m5_summary),
        "V4_pcap_drop": check_v4_pcap_drop(log_dir, config),
        "V5_policy": check_v5_policy(m5_dir, expected_policy, config),
        "V6_netem": check_v6_netem(netem_verify, netem_timeline, config,
                                    scenario_def=scenario_def,
                                    fault_timeline=fault_timeline),
        "V7_requests": check_v7_requests(m5_summary, config),
        "V8_cloud_outstanding": check_v8_cloud_outstanding(m5_summary),
    }
    failed = [k for k, v in checks.items() if not v["passed"]]
    return {"valid": len(failed) == 0, "checks": checks, "failed_codes": failed}
