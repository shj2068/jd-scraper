"""编排器事件模型：五类事件 + 固定路由。

编排器是确定性代码而非模型：同一事件序列 → 同一调用路径（无随机、无模型决策）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ids import new_id

EVENT_TYPES = (
    "weld.result",
    "judgement.ng",
    "drift.alert",
    "calibration.done",
    "knowledge.query",
)


@dataclass
class Event:
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = ""
    idempotency_key: str | None = None
    created_at_ms: float = 0.0
    source: str = "system"

    def __post_init__(self) -> None:
        if not self.event_id:
            self.event_id = new_id("EVT")

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "payload": self.payload,
            "event_id": self.event_id,
            "idempotency_key": self.idempotency_key,
            "created_at_ms": self.created_at_ms,
            "source": self.source,
        }
