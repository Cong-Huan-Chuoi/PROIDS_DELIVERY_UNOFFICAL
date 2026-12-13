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

            with self.log_path.open(
                "a",
                encoding="utf-8"
            ) as file:

                file.write(
                    line + "\n"
                )