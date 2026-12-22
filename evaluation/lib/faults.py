"""Fault injection: H5 blackhole/cloud_stop, H6 stress-ng (design v1.1 §6.4)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

try:
    from .netem import run_ssh as _run_ssh
except Exception:
    _run_ssh = None


class FaultManager:
    def __init__(self, fault_id: str, config: dict, cloud_ip: str,
                 cloud_port: int, cloud_ssh: str | None,
                 ssh_control_path: str | None,
                 log_path=None):
        self.fault_id = fault_id
        self.config = config
        self.cloud_ip = cloud_ip
        self.cloud_port = cloud_port
        self.cloud_ssh = cloud_ssh
        self.ssh_control_path = ssh_control_path
        self.log_path = log_path
        self._h6_proc = None

    def _ssh_cloud(self, cmd: str, timeout: float = 15.0) -> dict:
        """B3: run command on Cloud via SSH ControlMaster."""
        if _run_ssh is None or not self.cloud_ssh:
            return {"ok": False, "cmd": cmd, "error": "cloud_ssh not configured",
                    "returncode": None}
        try:
            r = _run_ssh(self.cloud_ssh, cmd,
                         control_path=self.ssh_control_path, timeout=timeout)
            return {
                "ok": r.returncode == 0,
                "cmd": cmd, "returncode": r.returncode,
                "stdout": r.stdout.strip()[:200],
                "stderr": r.stderr.strip()[:200],
            }
        except Exception as e:
            return {"ok": False, "cmd": cmd, "error": str(e), "returncode": None}

    def activate(self) -> dict:
        t0 = time.perf_counter()
        if self.fault_id == "H5":
            method = self.config.get("method", "blackhole")
            result = self._activate_h5(method)
        elif self.fault_id == "H6":
            result = self._activate_h6()
        else:
            raise ValueError(f"Unknown fault: {self.fault_id}")

        t1 = time.perf_counter()
        result["t_mono_before"] = t0
        result["t_mono_after"] = t1
        result["t_epoch"] = time.time()
        result["action"] = "activate"
        self._log(result)
        return result

    def deactivate(self) -> dict:
        t0 = time.perf_counter()
        if self.fault_id == "H5":
            method = self.config.get("method", "blackhole")
            result = self._deactivate_h5(method)
        elif self.fault_id == "H6":
            result = self._deactivate_h6()
        else:
            raise ValueError(f"Unknown fault: {self.fault_id}")

        t1 = time.perf_counter()
        result["t_mono_before"] = t0
        result["t_mono_after"] = t1
        result["t_epoch"] = time.time()
        result["action"] = "deactivate"
        self._log(result)
        return result

    # ---------------- H5 ----------------

    def _activate_h5(self, method: str) -> dict:
        if method == "blackhole":
            cmd = (
                f"sudo -n iptables -I OUTPUT 1 -d {self.cloud_ip} "
                f"-p tcp --dport {self.cloud_port} -j DROP"
            )
            r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
            return {"method": "blackhole", "cmd": cmd,
                    "returncode": r.returncode, "stderr": r.stderr.strip()[:200]}
        elif method == "cloud_stop":
            # B3: run on Cloud via SSH (not on Edge)
            result = self._ssh_cloud("proids-cloud-off")
            result["method"] = "cloud_stop"
            return result
        raise ValueError(f"H5 method: {method}")

    def _deactivate_h5(self, method: str) -> dict:
        if method == "blackhole":
            cmd = (
                f"sudo -n iptables -D OUTPUT -d {self.cloud_ip} "
                f"-p tcp --dport {self.cloud_port} -j DROP"
            )
            r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
            return {"method": "blackhole", "cmd": cmd,
                    "returncode": r.returncode, "stderr": r.stderr.strip()[:200]}
        elif method == "cloud_stop":
            # B3: restart Cloud over SSH in tmux session
            result = self._ssh_cloud("tmux new -d -s cloud proids-cloud-on")
            result["method"] = "cloud_stop"
            return result
        raise ValueError(f"H5 method: {method}")

    # ---------------- H6 ----------------

    def _activate_h6(self) -> dict:
        load = self.config.get("cpu_load_pct", 80)
        workers = self.config.get("workers", "auto")
        nice = self.config.get("nice", 0)
        fault_s = self.config.get("fault_s", 60)

        # B2: stress-ng --cpu N = N workers (0=auto). "0-0" invalid syntax.
        if workers == "auto":
            cpu_arg = "0"
        else:
            cpu_arg = str(int(workers))
        nice_arg = f"--nice {nice}" if nice else ""
        cmd = (
            f"sudo -n stress-ng --cpu {cpu_arg} --cpu-load {load} "
            f"--timeout {fault_s}s {nice_arg}"
        )

        # M1: redirect stderr to file (not PIPE - would block), then poll after 2s
        import tempfile
        stderr_file = tempfile.NamedTemporaryFile(
            prefix="h6_stderr_", suffix=".log", delete=False)
        stderr_path = stderr_file.name

        proc = subprocess.Popen(
            ["bash", "-c", cmd],
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
            start_new_session=True,
        )
        stderr_file.close()
        self._h6_proc = proc
        self._h6_stderr_path = stderr_path

        # M1: verify stress-ng is actually running (2s grace)
        time.sleep(2.0)
        rc = proc.poll()
        if rc is not None:
            # Process exited early → stress-ng failed (missing binary, sudo denied, etc.)
            try:
                stderr_text = Path(stderr_path).read_text()[:300]
            except Exception:
                stderr_text = ""
            return {
                "workers_arg": cpu_arg, "load_pct": load, "fault_s": fault_s,
                "cmd": cmd, "pid": proc.pid,
                "returncode": rc if rc != 0 else 1,
                "stderr": stderr_text,
                "error": f"stress-ng exited early (rc={rc})",
            }

        return {"workers_arg": cpu_arg, "load_pct": load, "fault_s": fault_s,
                "cmd": cmd, "pid": proc.pid, "returncode": 0}

    def _deactivate_h6(self) -> dict:
        # B2: kill by PID first
        killed_pid = None
        proc = getattr(self, "_h6_proc", None)
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
                killed_pid = proc.pid
            except Exception:
                try:
                    proc.kill()
                    killed_pid = proc.pid
                except Exception:
                    pass
            self._h6_proc = None

        # M1: cleanup stderr temp file
        stderr_path = getattr(self, "_h6_stderr_path", None)
        if stderr_path:
            try:
                Path(stderr_path).unlink(missing_ok=True)
            except Exception:
                pass
            self._h6_stderr_path = None

        # Fallback pkill (bracket trick)
        cmd = "sudo -n pkill -f '[s]tress-ng --cpu' 2>/dev/null || true"
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        return {"cmd": cmd, "killed_pid": killed_pid, "returncode": r.returncode}

    def _log(self, record: dict):
        if not self.log_path:
            return
        import json
        try:
            with self.log_path.open("a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass
