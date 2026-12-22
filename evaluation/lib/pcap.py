"""Pcap slicing utilities (design v1.1 §5.1)."""

from __future__ import annotations

import hashlib
from pathlib import Path


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def slice_pcap_by_time(in_path: Path, out_path: Path, slice_s: float) -> dict:
    """Cut pcap to first slice_s seconds (from first packet time).

    Requires scapy. Returns dict with ok, n_read, n_written, duration_s.
    """
    try:
        from scapy.all import PcapReader, PcapWriter
    except ImportError:
        return {"ok": False, "error": "scapy not installed (pip install scapy)"}

    in_path = Path(in_path)
    out_path = Path(out_path)
    if not in_path.exists():
        return {"ok": False, "error": f"input not found: {in_path}"}
    out_path.parent.mkdir(parents=True, exist_ok=True)

    n_read = 0
    n_written = 0
    t0 = None
    t_last = None

    try:
        with PcapReader(str(in_path)) as reader:
            with PcapWriter(str(out_path), sync=True) as writer:
                for pkt in reader:
                    n_read += 1
                    try:
                        pkt_time = float(pkt.time)
                    except Exception:
                        continue
                    if t0 is None:
                        t0 = pkt_time
                    t_rel = pkt_time - t0
                    if t_rel > slice_s:
                        break
                    writer.write(pkt)
                    n_written += 1
                    t_last = t_rel
    except Exception as e:
        return {"ok": False, "error": str(e), "n_read": n_read, "n_written": n_written}

    return {
        "ok": True,
        "n_read": n_read,
        "n_written": n_written,
        "duration_s": float(t_last or 0.0),
        "slice_s_requested": slice_s,
        "in_path": str(in_path),
        "out_path": str(out_path),
        "in_sha256": _sha256_file(in_path),
        "out_sha256": _sha256_file(out_path),
    }
