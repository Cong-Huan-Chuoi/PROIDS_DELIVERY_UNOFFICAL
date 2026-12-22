"""Start/stop Edge pipeline via tmux, parse output for READY/PASS."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path


READY_PATTERN = re.compile(r"\[M5\]\s+READY")
LOG_PATTERN = re.compile(r"^Log\s*:\s*(.+)$", re.MULTILINE)
PASS_PATTERN = re.compile(r"PRO-IDS EDGE:\s*PASS")
FAIL_PATTERN = re.compile(r"PRO-IDS EDGE:\s*FAIL")
RESULTS_PATTERN = re.compile(r"^Results:\s*(.+)$", re.MULTILINE)


class EdgeController:
    def __init__(self, project_root: Path, edge_on_cmd: str,
                 edge_off_cmd: str, policy_env: dict,
                 log_dir: Path, tmux_session: str):
        self.project_root = project_root
        self.edge_on_cmd = edge_on_cmd
        self.edge_off_cmd = edge_off_cmd
        self.policy_env = policy_env
        self.log_dir = log_dir
        self.tmux_session = tmux_session
        self.output_path = log_dir / "edge_output.log"

    def start(self) -> dict:
        """Start proids-edge-on-tee in a tmux session. Returns {ok, session}."""
        # Kill any existing session
        subprocess.run(
            ["tmux", "kill-session", "-t", self.tmux_session],
            capture_output=True, text=True,
        )

        # Create detached session
        r = subprocess.run(
            ["tmux", "new-session", "-d", "-s", self.tmux_session,
             "-x", "200", "-y", "50"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            return {"ok": False, "error": f"tmux new-session: {r.stderr}"}

        # Keep session alive after command exits
        subprocess.run(
            ["tmux", "set-option", "-t", self.tmux_session, "remain-on-exit", "on"],
            capture_output=True,
        )

        # Pipe-pane to capture output
        pipe_cmd = f"cat >> {self.output_path}"
        subprocess.run(
            ["tmux", "pipe-pane", "-t", self.tmux_session, "-o", pipe_cmd],
            capture_output=True,
        )

        # Build env prefix
        env_str = " ".join(f"{k}={v}" for k, v in self.policy_env.items())
        cmd_str = f"cd {self.project_root} && {env_str} {self.edge_on_cmd}"

        # Send command
        r = subprocess.run(
            ["tmux", "send-keys", "-t", self.tmux_session, cmd_str, "Enter"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            return {"ok": False, "error": f"tmux send-keys: {r.stderr}"}

        return {"ok": True, "session": self.tmux_session}

    def wait_ready(self, timeout_s: float = 120.0) -> dict:
        """Wait for [M5] READY in output file. Returns {ok, log_dir_from_output}."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if not self.output_path.exists():
                time.sleep(0.5)
                continue

            content = self.output_path.read_text(errors="ignore")
            if READY_PATTERN.search(content):
                m = LOG_PATTERN.search(content)
                log_dir = m.group(1).strip() if m else None
                return {"ok": True, "log_dir": log_dir, "timeout": False}

            if FAIL_PATTERN.search(content):
                return {"ok": False, "error": "Pipeline failed before READY",
                        "output_tail": content[-500:]}

            time.sleep(0.5)

        return {"ok": False, "error": f"timeout waiting for READY ({timeout_s}s)",
                "output_tail": (self.output_path.read_text(errors="ignore")[-500:]
                                if self.output_path.exists() else "")}

    def stop(self, timeout_s: float = 60.0) -> dict:
        """Run proids-edge-off, wait for PASS or exit."""
        r = subprocess.run(
            ["bash", "-c", f"{self.edge_off_cmd}"],
            capture_output=True, text=True, timeout=timeout_s,
        )

        # Wait for edge-on-tee to finish (PASS/FAIL in output)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.output_path.exists():
                content = self.output_path.read_text(errors="ignore")
                if PASS_PATTERN.search(content):
                    return {"ok": True, "status": "PASS"}
                if FAIL_PATTERN.search(content):
                    return {"ok": False, "status": "FAIL",
                            "output_tail": content[-1000:]}
            time.sleep(0.5)

        return {"ok": False, "status": "TIMEOUT",
                "output_tail": (self.output_path.read_text(errors="ignore")[-1000:]
                                if self.output_path.exists() else "")}

    def capture_log_dir(self) -> str | None:
        """Extract Log dir from output. Useful after stop."""
        if not self.output_path.exists():
            return None
        content = self.output_path.read_text(errors="ignore")
        m = LOG_PATTERN.search(content)
        return m.group(1).strip() if m else None

    def kill_session(self):
        """Force kill tmux session (for cleanup)."""
        subprocess.run(
            ["tmux", "kill-session", "-t", self.tmux_session],
            capture_output=True, text=True,
        )
