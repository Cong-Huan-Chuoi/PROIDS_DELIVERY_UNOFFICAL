"""Netem manager (design v1.1 §6, §15.2).

Supports mode=both (symmetric) and mode=edge_egress (asymmetric).
Converts link-level params (D, J, p, R) to per-side tc commands per §6.2.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path


# ============================================================
# SSH helpers
# ============================================================

def _ssh_base(control_path: str | None = None) -> list[str]:
    base = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
        "-o", "StrictHostKeyChecking=accept-new",
    ]
    if control_path:
        base += [
            "-o", f"ControlPath={control_path}",
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=3600",
        ]
    return base


def run_ssh(host: str, cmd: str, control_path: str | None = None,
            timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        _ssh_base(control_path) + [host, cmd],
        capture_output=True, text=True, timeout=timeout,
    )


def setup_ssh_control(host: str, control_path: str) -> dict:
    """Establish SSH ControlMaster. Returns {ok, error}."""
    try:
        r = run_ssh(host, "echo ok", control_path=control_path, timeout=10)
        if r.returncode == 0 and "ok" in r.stdout:
            return {"ok": True}
        return {"ok": False, "error": r.stderr.strip() or "ssh failed"}
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"ok": False, "error": str(e)}


def run_local(cmd: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout,
    )


def run_sudo(cmd: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return run_local(f"sudo -n {cmd}", timeout=timeout)


# ============================================================
# Rate parsing
# ============================================================

_RATE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmg]?)bit$")


def parse_rate(rate_str: str) -> int:
    m = _RATE_RE.match(rate_str.strip().lower())
    if not m:
        raise ValueError(f"Rate không hợp lệ: {rate_str}")
    val = float(m.group(1))
    unit = m.group(2)
    return int(val * {"": 1, "k": 1000, "m": 1_000_000, "g": 1_000_000_000}[unit])


def format_rate(bps: int) -> str:
    if bps >= 1_000_000 and bps % 1_000_000 == 0:
        return f"{bps // 1_000_000}mbit"
    if bps >= 1000 and bps % 1000 == 0:
        return f"{bps // 1000}kbit"
    return f"{bps}bit"


# ============================================================
# tc command building
# ============================================================

@dataclass
class TcCommands:
    commands: list[str]
    describe: str = ""

    def as_list(self) -> list[str]:
        return list(self.commands)


def build_tc_commands(iface: str, phase_dict: dict, mode: str,
                      loss_basis: str = "per_direction",
                      jitter_split: str = "sqrt2",
                      action: str = "replace",
                      use_netem_rate: bool = False) -> TcCommands:
    """Build tc commands for one interface. Handles netem-only, rate-only, or htb+netem."""
    if phase_dict.get("netem_raw"):
        cmd = f"tc qdisc {action} dev {iface} root netem {phase_dict['netem_raw']}"
        return TcCommands([cmd], f"raw:{phase_dict['netem_raw']}")

    delay = float(phase_dict.get("delay_ms", 0.0))
    jitter = float(phase_dict.get("jitter_ms", 0.0))
    loss = float(phase_dict.get("loss_pct", 0.0))
    rate_str = phase_dict.get("rate")
    rate_bps = parse_rate(rate_str) if rate_str else None

    # Per-side conversion
    if mode == "both":
        d_side = delay / 2.0
        j_side = jitter / math.sqrt(2) if jitter_split == "sqrt2" else jitter / 2.0
        if loss_basis == "per_direction":
            p_side = loss
        else:  # round_trip
            p_side = 100.0 * (1.0 - math.sqrt(1.0 - loss / 100.0)) if loss > 0 else 0.0
        r_side = rate_bps
    else:  # edge_egress
        d_side, j_side, p_side, r_side = delay, jitter, loss, rate_bps

    has_delay = d_side > 0
    has_jitter = j_side > 0
    has_loss = p_side > 0
    has_rate = r_side is not None

    if not has_rate:
        parts = []
        if has_delay or has_jitter:
            if has_jitter:
                parts.append(f"delay {d_side:.2f}ms {j_side:.2f}ms distribution normal")
            else:
                parts.append(f"delay {d_side:.2f}ms")
        if has_loss:
            parts.append(f"loss {p_side:.2f}%")
        netem_arg = " ".join(parts)
        cmd = f"tc qdisc {action} dev {iface} root netem {netem_arg}".rstrip()
        return TcCommands([cmd], f"netem:{netem_arg or 'empty'}")

    # B7: netem rate (single qdisc, per design §6.1) — optional via use_netem_rate
    rate_fmt = format_rate(r_side)
    parts = []
    if has_delay or has_jitter:
        if has_jitter:
            parts.append(f"delay {d_side:.2f}ms {j_side:.2f}ms distribution normal")
        else:
            parts.append(f"delay {d_side:.2f}ms")
    if has_loss:
        parts.append(f"loss {p_side:.2f}%")
    netem_arg = " ".join(parts)

    if use_netem_rate:
        # B7: single netem qdisc with rate (matches design)
        rate_parts = list(parts)
        rate_parts.append(f"rate {rate_fmt}")
        full_arg = " ".join(rate_parts)
        cmd = f"tc qdisc {action} dev {iface} root netem {full_arg}".rstrip()
        return TcCommands([cmd], f"netem+rate:{rate_fmt}")

    # Fallback: HTB + nested netem
    if action == "replace":
        cmds = [
            f"tc qdisc replace dev {iface} root handle 1: htb default 1",
            f"tc class replace dev {iface} parent 1: classid 1:1 htb rate {rate_fmt} burst 32kbit",
        ]
        if netem_arg:
            cmds.append(f"tc qdisc replace dev {iface} parent 1:1 handle 10: netem {netem_arg}")
        return TcCommands(cmds, f"htb+netem rate={rate_fmt}")
    else:
        if netem_arg:
            cmd = f"tc qdisc change dev {iface} parent 1:1 handle 10: netem {netem_arg}"
            return TcCommands([cmd], f"change netem:{netem_arg}")
        return TcCommands([], "noop")


# ============================================================
# NetemManager
# ============================================================

class NetemManager:
    def __init__(self, mode: str, edge_if: str, cloud_if: str | None,
                 cloud_ssh: str | None, ssh_control_path: str | None,
                 cloud_ip: str, loss_basis: str = "per_direction",
                 jitter_split: str = "sqrt2",
                 log_path: Path | None = None,
                 skew_max_ms: float = 300.0,
                 use_netem_rate: bool = False):
        if mode not in ("both", "edge_egress"):
            raise ValueError(f"netem.mode: {mode}")
        if mode == "both" and (not cloud_if or not cloud_ssh):
            raise ValueError("mode='both' requires cloud_if and cloud_ssh")
        self.mode = mode
        self.edge_if = edge_if
        self.cloud_if = cloud_if
        self.cloud_ssh = cloud_ssh
        self.ssh_control_path = ssh_control_path
        self.cloud_ip = cloud_ip
        self.loss_basis = loss_basis
        self.jitter_split = jitter_split
        self.log_path = log_path
        self.skew_max_ms = skew_max_ms
        self.use_netem_rate = use_netem_rate

    def _sides(self) -> list[str]:
        return ["edge", "cloud"] if self.mode == "both" else ["edge"]

    def _iface(self, side: str) -> str:
        return self.edge_if if side == "edge" else self.cloud_if

    def _exec_on(self, side: str, cmd: str) -> dict:
        t0 = time.perf_counter()
        if side == "edge":
            r = run_sudo(cmd)
        else:
            r = run_ssh(self.cloud_ssh, f"sudo -n {cmd}",
                        control_path=self.ssh_control_path)
        t1 = time.perf_counter()
        return {
            "side": side, "cmd": cmd,
            "t_mono_before": t0, "t_mono_after": t1,
            "t_epoch": time.time(),
            "returncode": r.returncode,
            "stdout": r.stdout.strip()[:200],
            "stderr": r.stderr.strip()[:200],
        }

    def apply(self, phase_dict: dict, action: str = "replace") -> dict:
        records: dict[str, list[dict]] = {}

        def _apply_side(side: str):
            iface = self._iface(side)
            cmds = build_tc_commands(
                iface, phase_dict, self.mode,
                self.loss_basis, self.jitter_split, action,
                use_netem_rate=self.use_netem_rate,
            )
            records[side] = [self._exec_on(side, c) for c in cmds.as_list()]

        # B8: parallel execution for mode=both (reduces skew)
        if self.mode == "both" and len(self._sides()) == 2:
            t1 = threading.Thread(target=_apply_side, args=("edge",))
            t2 = threading.Thread(target=_apply_side, args=("cloud",))
            t1.start(); t2.start()
            t1.join(); t2.join()
        else:
            for side in self._sides():
                _apply_side(side)

        # B8: skew = completion gap (when both sides have fully applied new state)
        skew_ms = None
        if self.mode == "both" and "edge" in records and "cloud" in records:
            e_end = records["edge"][-1]["t_mono_after"]
            c_end = records["cloud"][-1]["t_mono_after"]
            skew_ms = abs(e_end - c_end) * 1000.0

        # N2: assert all sides actually applied (avoid silent thread failure)
        expected_sides = self._sides()
        missing_sides = [s for s in expected_sides if s not in records]
        if missing_sides:
            raise RuntimeError(
                f"netem apply: missing side records {missing_sides} "
                f"(mode={self.mode}, action={action})"
            )

        # N2: collect any failed commands
        failed_cmds = []
        for side, cmds in records.items():
            for cmd in cmds:
                if cmd.get("returncode") != 0:
                    failed_cmds.append({
                        "side": side, "cmd": cmd.get("cmd"),
                        "returncode": cmd.get("returncode"),
                        "stderr": cmd.get("stderr", "")[:100],
                    })

        result = {
            "action": action, "phase": phase_dict, "mode": self.mode,
            "records": records, "skew_ms": skew_ms,
            "skew_ok": skew_ms is None or skew_ms <= self.skew_max_ms,
            "failed_commands": failed_cmds,
            "all_ok": len(failed_cmds) == 0,
            "timestamp": time.time(),
        }
        self._log(result)
        return result

    def change(self, phase_dict: dict) -> dict:
        return self.apply(phase_dict, action="change")

    def reset(self) -> dict:
        records = {}
        for side in self._sides():
            iface = self._iface(side)
            cmd = f"tc qdisc del dev {iface} root 2>/dev/null || true"
            records[side] = self._exec_on(side, cmd)
        result = {"action": "reset", "mode": self.mode,
                  "records": records, "timestamp": time.time()}
        self._log(result)
        return result

    def is_clean(self) -> dict:
        issues = []
        for side in self._sides():
            iface = self._iface(side)
            try:
                if side == "edge":
                    r = run_local(f"tc qdisc show dev {iface}")
                else:
                    r = run_ssh(self.cloud_ssh, f"tc qdisc show dev {iface}",
                                control_path=self.ssh_control_path)
                if any(w in r.stdout for w in ("netem", "htb", "tbf")):
                    issues.append(f"{side}: {r.stdout.strip()[:120]}")
            except Exception as e:
                issues.append(f"{side}: {e}")
        return {"clean": len(issues) == 0, "issues": issues}

    def ping_baseline(self, count: int = 50) -> dict:
        return self._ping(count)

    def verify(self, phase_dict: dict, ping_count: int = 100,
               baseline_ms: float | None = None,
               rtt_tol_frac: float = 0.20, rtt_tol_ms_min: float = 5.0,
               loss_tol_abs: float = 0.02) -> dict:
        expected_delay = float(phase_dict.get("delay_ms", 0.0))
        expected_loss = float(phase_dict.get("loss_pct", 0.0))
        if self.mode == "edge_egress":
            expected_loss_rt = expected_loss
        else:
            if self.loss_basis == "per_direction":
                p = expected_loss / 100.0
                expected_loss_rt = 100.0 * (1.0 - (1.0 - p) ** 2)
            else:
                expected_loss_rt = expected_loss

        ping_result = self._ping(ping_count)
        obs_med = ping_result.get("median_ms")
        obs_loss = ping_result.get("loss_pct")

        issues = []
        tol_ms = max(rtt_tol_frac * expected_delay, rtt_tol_ms_min)
        expected_rtt = (baseline_ms or 0.0) + expected_delay

        # B1: full RTT check both directions when baseline available
        if baseline_ms is not None and obs_med is not None and expected_delay > 0:
            if abs(obs_med - expected_rtt) > tol_ms:
                issues.append(
                    f"RTT {obs_med:.1f}ms != expected {expected_rtt:.1f}ms ±{tol_ms:.1f}ms"
                )
        elif obs_med is not None and expected_delay > 0:
            if obs_med < expected_delay - tol_ms:
                issues.append(f"RTT {obs_med:.1f}ms < expected ≥{expected_delay - tol_ms:.1f}ms")

        # B1: coarse loss check (ping sampling noisy; allow 50% relative floor)
        if expected_loss_rt > 0 and obs_loss is not None:
            loss_tol_pct = max(loss_tol_abs * 100, expected_loss_rt * 0.5)
            if abs(obs_loss - expected_loss_rt) > loss_tol_pct:
                issues.append(
                    f"loss {obs_loss:.1f}% != expected {expected_loss_rt:.1f}% ±{loss_tol_pct:.1f}%"
                )

        return {
            "expected_delay_ms": expected_delay,
            "baseline_ms": baseline_ms,
            "expected_rtt_ms": expected_rtt,
            "observed_median_ms": obs_med,
            "tolerance_ms": tol_ms,
            "expected_loss_pct": expected_loss_rt,
            "observed_loss_pct": obs_loss,
            "ping_result": ping_result,
            "passed": len(issues) == 0,
            "issues": issues,
            "timestamp": time.time(),
        }

    def _ping(self, count: int = 100) -> dict:
        interval = 0.2
        try:
            r = run_local(f"ping -c {count} -i {interval} -W 1 {self.cloud_ip}",
                          timeout=count * interval + 30)
        except subprocess.TimeoutExpired:
            return {"error": "ping timeout"}

        times = []
        loss_pct = None
        for line in r.stdout.splitlines():
            m = re.search(r"time=(\d+\.?\d*)\s*ms", line)
            if m:
                times.append(float(m.group(1)))
            m2 = re.search(r"(\d+(?:\.\d+)?)% packet loss", line)
            if m2:
                loss_pct = float(m2.group(1))
        times.sort()
        return {
            "n": len(times),
            "median_ms": times[len(times) // 2] if times else None,
            "min_ms": min(times) if times else None,
            "max_ms": max(times) if times else None,
            "loss_pct": loss_pct,
            "returncode": r.returncode,
        }

    def _log(self, record: dict):
        if not self.log_path:
            return
        try:
            with self.log_path.open("a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass
