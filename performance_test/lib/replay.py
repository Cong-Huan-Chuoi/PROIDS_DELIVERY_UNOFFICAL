"""tcpreplay wrapper with K multiplier (design v1.1 §7 step 6)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path


class ReplayController:
    def __init__(self, pcap_path: Path, K: float, netns: str,
                 gen_if: str, timeout_s: float = 3600.0):
        self.pcap_path = pcap_path
        self.K = K
        self.netns = netns
        self.gen_if = gen_if
        self.timeout_s = timeout_s

    def preflight(self) -> dict:
        """Verify: pcap exists, no default route in gen netns, ip_forward=0."""
        issues = []
        if not self.pcap_path.exists():
            issues.append(f"pcap not found: {self.pcap_path}")

        # Check no default route in gen
        r = subprocess.run(
            ["bash", "-c", f"sudo -n ip netns exec {self.netns} ip route show default"],
            capture_output=True, text=True,
        )
        if r.stdout.strip():
            issues.append(f"gen netns has default route: {r.stdout.strip()}")

        # Check ip_forward=0
        r = subprocess.run(
            ["bash", "-c", "sysctl -n net.ipv4.ip_forward"],
            capture_output=True, text=True,
        )
        if r.stdout.strip() != "0":
            issues.append(f"ip_forward={r.stdout.strip()} (expected 0)")

        return {"ok": len(issues) == 0, "issues": issues}

    def run(self) -> dict:
        """Execute tcpreplay. Returns {ok, duration_s, stdout_tail, stderr_tail}."""
        cmd = [
            "sudo", "-n", "ip", "netns", "exec", self.netns,
            "tcpreplay",
            "-i", self.gen_if,
            f"--multiplier={self.K}",
            "--loop=1",
            str(self.pcap_path),
        ]
        t0 = time.monotonic()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=self.timeout_s)
            duration = time.monotonic() - t0
            return {
                "ok": r.returncode == 0,
                "returncode": r.returncode,
                "duration_s": duration,
                "stdout_tail": r.stdout[-1000:] if r.stdout else "",
                "stderr_tail": r.stderr[-1000:] if r.stderr else "",
            }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "returncode": None,
                "duration_s": self.timeout_s,
                "error": "tcpreplay timeout",
            }
