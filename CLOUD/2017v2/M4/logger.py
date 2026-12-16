# -*- coding: utf-8 -*-
"""
M4 - DECISION LOGGER

Ghi quyết định thành JSON Lines (.jsonl).
Thread-safe để có thể dùng trong môi trường nhiều worker.
"""

from __future__ import annotations

import json
import threading

from pathlib import Path
from typing import Any


class M4Logger:

    def __init__(
        self,
        log_path: str | Path
    ):

        self.log_path = Path(
            log_path
        ).expanduser()

        self.log_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        self.lock = threading.Lock()

        # PRO-IDS B3.2: persistent append-only log stream.
        self._stream = None
        self._closed = False

        # PRO-IDS B3.3: synchronous batch logging.
        self.batch_size = 100
        self._pending = []
        self.batch_count = 0
        self.written_records = 0
        self._failed = False

    def log(
        self,
        record: Any
    ) -> None:

        if hasattr(record, "to_dict"):

            data = record.to_dict()

        elif isinstance(record, dict):

            data = record

        else:

            raise TypeError(
                "M4Logger expects an object with to_dict() "
                "or a dictionary."
            )

        line = json.dumps(
            data,
            ensure_ascii=False,
            allow_nan=False,
            default=str
        )

        with self.lock:

            if self._closed or self._failed:
                raise RuntimeError(
                    "M4Logger is closed or failed"
                )

            self._pending.append(line + "\n")

            if len(self._pending) >= self.batch_size:
                self._flush_batch_locked()

    def _flush_batch_locked(self) -> None:
        """Write the pending batch while holding the logger lock."""

        if not self._pending:
            return

        try:

            if self._stream is None:
                self._stream = self.log_path.open(
                    "a",
                    encoding="utf-8"
                )

            payload = "".join(self._pending)

            written = self._stream.write(payload)

            if written != len(payload):
                raise OSError("Incomplete M4 log write")

            self._stream.flush()

        except Exception:

            # Avoid retrying an uncertain partial write.
            self._failed = True
            raise

        self.written_records += len(self._pending)
        self.batch_count += 1

        self._pending.clear()

    def close(self) -> None:
        """Flush the final partial batch and close the stream."""

        with self.lock:

            if self._closed:
                return

            try:

                if self._failed:
                    raise RuntimeError(
                        "M4Logger previously failed"
                    )

                self._flush_batch_locked()

            finally:

                self._closed = True

                if self._stream is not None:
                    self._stream.close()
                    self._stream = None
