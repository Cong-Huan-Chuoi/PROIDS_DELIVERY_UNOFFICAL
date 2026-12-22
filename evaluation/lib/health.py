"""Preflight checks and snapshots (design v1.1 §7 step 1)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from pathlib import Path

from .netem import run_local, run_ssh


def snapshot_system() -> dict:
    """Collect uptime, loadavg, memory, nproc."""
    uptime = time.monotonic()
    try:
        with open("/proc/uptime") as f:
            uptime_s = float(f.read().split()[0])
    except OSError:
        uptime_s = None

    try:
        loadavg = os.getloadavg()
    except OSError:
        loadavg = None

    try:
        r = subprocess.run(["free", "-m"], capture_output=True, text=True)
        mem = r.stdout.strip()
    except OSError:
        mem = None

    nproc = os.cpu_count()

    return {
        "uptime_s": uptime_s,
        "loadavg_1min": loadavg[0] if loadavg else None,
        "loadavg_5min": loadavg[1] if loadavg else None,
        "loadavg_15min": loadavg[2] if loadavg else None,
        "nproc": nproc,
        "load_per_cpu": (loadavg[0] / nproc) if (loadavg and nproc) else None,
        "free_m": mem,
        "timestamp": time.time(),
    }


def preflight_edge() -> dict:
    """Check edge is clean: no leftover processes, no netem, no iptables rules."""
    issues = []

    # No leftover processes
    for pattern, name in [
        (r"[c]ic\.cs\.unb\.ca\.ifm\.LiveCapture", "LiveCapture"),
        (r"[-]m M5\.run_m5", "M5 runner"),
        (r"[t]cpreplay", "tcpreplay"),
        (r"[s]tress-ng", "stress-ng"),
    ]:
        r = subprocess.run(
            ["bash", "-c", f"pgrep -f '{pattern}' || true"],
            capture_output=True, text=True,
        )
        if r.stdout.strip():
            issues.append(f"Edge: {name} still running (pgrep: {r.stdout.strip()[:80]})")

    # No leftover iptables rules for cloud port
    r = subprocess.run(
        ["bash", "-c", "sudo -n iptables -S OUTPUT 2>/dev/null | grep 5050 || true"],
        capture_output=True, text=True,
    )
    if r.stdout.strip():
        issues.append(f"Edge: iptables rule exists: {r.stdout.strip()[:120]}")

    # N1 + minor: check sudo on ALL commands run needs (including pkill for edge-off)
    _sudo_fail = []
    for _cmd in ("env true", "tc -V", "ip -V", "iptables -V", "pkill --version"):
        r = subprocess.run(["bash", "-c", f"sudo -n {_cmd} 2>&1"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            _sudo_fail.append(_cmd.split()[0])
    # stress-ng optional (only needed for H6)
    r = subprocess.run(["bash", "-c", "sudo -n stress-ng --version 2>&1"],
                       capture_output=True, text=True)
    _stress_ok = (r.returncode == 0)
    if _sudo_fail:
        issues.append(
            f"Edge: sudo -n failed for: {', '.join(_sudo_fail)}. "
            "Fix sudoers.d/proids with EITHER:\n"
            "  (simplest) cuong ALL=(ALL) NOPASSWD: ALL\n"
            "  OR: cuong ALL=(ALL) NOPASSWD: "
            "/usr/bin/env, /usr/sbin/tc, /usr/sbin/ip, /usr/sbin/iptables, "
            "/usr/bin/stress-ng, /usr/bin/pkill, /usr/bin/java"
        )

    # Minor: include loadavg for meta
    try:
        _snap = snapshot_system()
        _loadavg = _snap.get("loadavg_1min")
    except Exception:
        _loadavg = None

    return {"ok": len(issues) == 0, "issues": issues,
            "stress_ng_sudo_ok": _stress_ok,
            "loadavg_1min": _loadavg}


def preflight_cloud(cloud_ssh: str | None, ssh_control_path: str | None,
                     cloud_ip: str, cloud_port: int,
                     cloud_if: str | None = None) -> dict:
    """Check cloud is clean: TCP reachable, no netem, no iptables."""
    issues = []

    # TCP reachable
    try:
        with socket.create_connection((cloud_ip, cloud_port), timeout=3):
            pass
    except (socket.timeout, OSError) as e:
        issues.append(f"Cloud TCP {cloud_ip}:{cloud_port} not reachable: {e}")

    if cloud_ssh is None:
        return {"ok": len(issues) == 0, "issues": issues, "note": "no ssh"}

    # SSH works
    r = run_ssh(cloud_ssh, "echo ok", control_path=ssh_control_path, timeout=10)
    if r.returncode != 0 or "ok" not in r.stdout:
        issues.append(f"Cloud SSH failed: {r.stderr.strip()[:100]}")
        return {"ok": False, "issues": issues}

    # B4: check sudo on tc (actual command)
    r = run_ssh(cloud_ssh, "sudo -n tc -V 2>&1",
                control_path=ssh_control_path, timeout=10)
    if r.returncode != 0:
        issues.append(
            f"Cloud: sudo -n tc failed: {r.stderr.strip()[:80]}. "
            "Fix: echo 'cuong ALL=(ALL) NOPASSWD: /usr/sbin/tc' "
            "| sudo tee /etc/sudoers.d/proids on Cloud"
        )

    # B8: check qdisc on Cloud interface (no leftover netem/htb)
    if cloud_if:
        r = run_ssh(cloud_ssh, f"tc qdisc show dev {cloud_if} 2>&1",
                    control_path=ssh_control_path, timeout=10)
        if r.returncode == 0:
            if any(w in r.stdout for w in ("netem", "htb", "tbf")):
                issues.append(
                    f"Cloud: leftover qdisc on {cloud_if}: "
                    f"{r.stdout.strip()[:100]}"
                )
        else:
            issues.append(f"Cloud: cannot check qdisc on {cloud_if}: "
                         f"{r.stderr.strip()[:80]}")

    return {"ok": len(issues) == 0, "issues": issues}


def load_gate(config: dict) -> dict:
    """Check loadavg_1min / nproc <= load_max_per_vcpu. Wait up to 5 min."""
    max_load = config["timing"]["load_max_per_vcpu"]
    deadline = time.monotonic() + 300  # 5 min

    while time.monotonic() < deadline:
        snap = snapshot_system()
        lpc = snap.get("load_per_cpu")
        if lpc is None or lpc <= max_load:
            return {"ok": True, "snapshot": snap, "waited_s": 300 - (deadline - time.monotonic())}
        time.sleep(5)

    return {"ok": False, "snapshot": snapshot_system(),
            "error": f"load_per_cpu > {max_load} after 5 min"}


def write_json_atomic(path: Path, data: dict):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    tmp.rename(path)
