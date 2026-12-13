# -*- coding: utf-8 -*-
"""
M4 - ACTION DEFINITIONS
PRO-IDS / CICIDS2017v2

Action codes are kept stable for M5:
    0 = EDGE
    1 = CLOUD
    2 = REJECT
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import IntEnum
from typing import Any


class Action(IntEnum):
    EDGE = 0
    CLOUD = 1
    REJECT = 2


@dataclass
class RouteEvaluation:
    """Các giá trị trung gian khi đánh giá một route."""

    route: str

    available: bool = False
    prediction_valid: bool = False

    # Risk classification cost, đơn vị gốc [0, C_MAX].
    risk_score: float | None = None

    # Latency predictor output.
    # latency_p95_ms đã gồm calibration và toàn bộ thời gian
    # dispatch -> Edge nhận response.
    raw_latency_ms: float | None = None
    eta_ms: float | None = None
    latency_p95_ms: float | None = None

    # Deadline và thời gian dự đoán.
    delta_ms: float | None = None

    elapsed_ms: float | None = None
    deadline_total_ms: float | None = None
    deadline_remaining_ms: float | None = None

    predicted_dispatch_to_completion_ms: float | None = None
    predicted_total_completion_ms: float | None = None

    # Truyền dữ liệu.
    transfer_bytes: float | None = None

    # Các thành phần của Eq. (32).
    risk_component: float | None = None
    latency_component: float | None = None
    transmission_component: float | None = None
    total_cost: float | None = None

    deadline_feasible: bool = False

    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Decision:
    """Kết quả quyết định M4, được M5 sử dụng."""

    request_id: str

    action: Action

    reason: str

    candidates: dict[str, RouteEvaluation] = field(
        default_factory=dict
    )

    selected_metrics: dict[str, Any] = field(
        default_factory=dict
    )

    # Thời gian deadline còn lại tại thời điểm quyết định.
    # Không phải deadline budget ban đầu.
    deadline_ms: float | None = None

    state_age_ms: float | None = None

    decision_context: dict[str, Any] = field(
        default_factory=dict
    )

    error: str | None = None

    timestamp: float = 0.0

    @property
    def action_id(self) -> int:
        return int(self.action)

    @property
    def action_name(self) -> str:
        return self.action.name.lower()

    def to_dict(self) -> dict[str, Any]:

        return {
            "request_id": self.request_id,

            "action_id": self.action_id,

            "action": self.action_name,

            "reason": self.reason,

            "deadline_ms": self.deadline_ms,

            "state_age_ms": self.state_age_ms,

            "selected_metrics": self.selected_metrics,

            "candidates": {
                name: candidate.to_dict()
                for name, candidate in self.candidates.items()
            },

            "decision_context": self.decision_context,

            "error": self.error,

            "timestamp": self.timestamp,
        }