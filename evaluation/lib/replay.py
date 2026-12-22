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
        self._log_file = None
        self._log_path = None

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
        """Execute tcpreplay (blocking). Kept for backwards compat."""
        info = self.start()
        return self.wait(info["proc"], timeout=self.timeout_s)

    def start(self, log_path: Path | None = None) -> dict:
        """Start tcpreplay non-blocking with output redirected to log file.

        B8-pipe-fix: using PIPE + poll() deadlocks when pipe buffer fills
        (~64KB). Redirect stdout/stderr to file instead — no buffer limit.
        """
        cmd = [
            "sudo", "-n", "ip", "netns", "exec", self.netns,
            "tcpreplay",
            "-i", self.gen_if,
            f"--multiplier={self.K}",
            "--loop=1",
            str(self.pcap_path),
        ]
        # B8: redirect to file (not PIPE) to avoid buffer deadlock
        self._log_file = None
        self._log_path = None
        if log_path is not None:
            log_path = Path(log_path)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = open(log_path, "w")
            self._log_path = log_path
            stdout_target = self._log_file
            stderr_target = subprocess.STDOUT
        else:
            stdout_target = subprocess.DEVNULL
            stderr_target = subprocess.DEVNULL

        proc = subprocess.Popen(
            cmd, stdout=stdout_target, stderr=stderr_target, text=True,
        )
        return {
            "proc": proc,
            "cmd": cmd,
            "t_start": time.monotonic(),
            "log_path": str(log_path) if log_path else None,
        }

    def wait(self, proc, timeout: float = 3600.0,
             log_path: Path | None = None) -> dict:
        """Wait for tcpreplay to finish. Reads tail from log file."""
        t0 = time.monotonic()
        try:
            rc = proc.wait(timeout=timeout)
            duration = time.monotonic() - t0
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            self._close_log()
            return {
                "ok": False,
                "returncode": None,
                "duration_s": timeout,
                "error": "tcpreplay timeout",
            }

        self._close_log()
        log_tail = ""
        p = log_path or self._log_path
        if p is not None:
            try:
                log_tail = Path(p).read_text(errors="ignore")[-1000:]
            except Exception:
                pass
        return {
            "ok": rc == 0,
            "returncode": rc,
            "duration_s": duration,
            "log_tail": log_tail,
            "log_path": str(p) if p else None,
        }

    def kill(self) -> dict:
        """Kill any running tcpreplay process via pkill + close log."""
        r = subprocess.run(
            ["sudo", "-n", "pkill", "-x", "tcpreplay"],
            capture_output=True, text=True,
        )
        self._close_log()
        return {"killed": r.returncode == 0, "returncode": r.returncode}

    def _close_log(self):
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
