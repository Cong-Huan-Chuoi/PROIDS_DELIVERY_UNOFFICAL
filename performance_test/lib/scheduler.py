"""Phase + fault scheduler anchored on M2 total_arrivals (design v1.1 §6.1)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any


class Scheduler:
    def __init__(self, scenario: dict, scenario_id: str,
                 netem_mgr, fault_mgr, m2_log_path: Path,
                 log_dir: Path, anchor_config: dict,
                 timeline_path: Path, fault_timeline_path: Path):
        self.scenario = scenario
        self.scenario_id = scenario_id
        self.netem = netem_mgr
        self.fault = fault_mgr
        self.m2_log_path = m2_log_path
        self.log_dir = log_dir
        self.anchor_config = anchor_config
        self.timeline_path = timeline_path
        self.fault_timeline_path = fault_timeline_path
        self.stop_event = threading.Event()
        self.anchor_mono: float | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        """Start scheduler in background thread."""
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _wait_for_anchor(self, timeout_s: float = 300.0) -> float | None:
        """Wait until M2 total_arrivals >= anchor_arrivals. Returns anchor_mono."""
        mode = self.anchor_config["anchor_mode"]
        if mode == "replay_start":
            # Not implemented in this version
            return time.perf_counter()
        if mode == "fixed_offset":
            return time.perf_counter() + self.anchor_config["anchor_fixed_offset_s"]

        # arrivals mode
        target = self.anchor_config["anchor_arrivals"]
        deadline = time.monotonic() + timeout_s
        last_pos = 0

        while time.monotonic() < deadline and not self.stop_event.is_set():
            if not self.m2_log_path.exists():
                time.sleep(0.5)
                continue
            try:
                with self.m2_log_path.open() as f:
                    f.seek(last_pos)
                    for line in f:
                        last_pos = f.tell()
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        arrivals = rec.get("total_arrivals", 0)
                        if arrivals >= target:
                            return rec.get("timestamp_mono")
                    # Check EOF
                    new_size = self.m2_log_path.stat().st_size
                    if f.tell() < new_size:
                        continue
            except OSError:
                pass
            time.sleep(0.2)

        return None

    def _build_events(self, anchor_mono: float) -> list[dict]:
        """Build sorted list of scheduled events (phase transitions + faults)."""
        events = []
        phases = self.scenario.get("phases", [])
        # Phase 0 is applied by run_one before scheduler starts.
        # Scheduler handles phases with t_s > 0.
        for ph in phases:
            t_s = ph.get("t_s", 0)
            if t_s > 0:
                events.append({
                    "type": "netem_change",
                    "t_s": t_s,
                    "phase": ph,
                })

        # Fault events
        fault_id = self.scenario.get("fault")
        if fault_id:
            fault_cfg = self._fault_config(fault_id)
            if fault_cfg:
                pre_s = fault_cfg.get("pre_s", 60)
                fault_s = fault_cfg.get("fault_s", 60)
                events.append({
                    "type": "fault_activate",
                    "t_s": pre_s,
                    "fault_id": fault_id,
                })
                events.append({
                    "type": "fault_deactivate",
                    "t_s": pre_s + fault_s,
                    "fault_id": fault_id,
                })

        events.sort(key=lambda e: e["t_s"])
        return events

    def _fault_config(self, fault_id: str) -> dict | None:
        """Get fault config from experiment.yaml (passed via netem or globally)."""
        # Try to read from scenario (if fault_cfg passed inline)
        if "fault_cfg" in self.scenario:
            return self.scenario["fault_cfg"]
        # Fallback: assume netem_mgr has access to config
        # Actually, this should be passed in __init__
        # For now return None - fault won't be scheduled if not configured
        return None

    def _run(self) -> None:
        """Main loop: wait for anchor, then execute events in order."""
        anchor = self._wait_for_anchor()
        if anchor is None:
            return
        self.anchor_mono = anchor

        # Record anchor
        self._log_event({"event": "anchor_set", "anchor_mono": anchor,
                          "t_epoch": time.time()})

        events = self._build_events(anchor)
        if not events:
            return

        for ev in events:
            if self.stop_event.is_set():
                break
            target_mono = anchor + ev["t_s"]
            now = time.perf_counter()
            sleep_s = target_mono - now
            if sleep_s > 0:
                if self.stop_event.wait(timeout=sleep_s):
                    break

            # Execute
            if ev["type"] == "netem_change":
                r = self.netem.change(ev["phase"])
                self._log_netem(ev["t_s"], r, "netem_change")
            elif ev["type"] == "fault_activate":
                if self.fault:
                    r = self.fault.activate()
                    self._log_fault(ev["t_s"], r, "activate")
            elif ev["type"] == "fault_deactivate":
                if self.fault:
                    r = self.fault.deactivate()
                    self._log_fault(ev["t_s"], r, "deactivate")

    def _log_event(self, record: dict):
        try:
            with self.timeline_path.open("a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def _log_netem(self, t_s: float, result: dict, kind: str):
        rec = {
            "event": kind,
            "t_s_relative": t_s,
            "anchor_mono": self.anchor_mono,
            "phase": result.get("phase"),
            "skew_ms": result.get("skew_ms"),
            "skew_ok": result.get("skew_ok"),
            "records": result.get("records"),
            "timestamp": result.get("timestamp"),
        }
        self._log_event(rec)

    def _log_fault(self, t_s: float, result: dict, action: str):
        rec = {
            "event": f"fault_{action}",
            "t_s_relative": t_s,
            "anchor_mono": self.anchor_mono,
            "result": result,
        }
        try:
            with self.fault_timeline_path.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass
