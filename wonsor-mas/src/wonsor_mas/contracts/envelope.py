"""契约消息信封（表 5-2 的统一外层）。

所有跨子智能体、跨层通信都必须使用带版本号的契约消息；信封携带 trace 键、
幂等键与审计四要素中的证据编号。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ids import new_message_id


@dataclass(frozen=True)
class Message:
    contract: str
    version: str
    payload: dict[str, Any]
    producer: str
    trace_key: str
    message_id: str = ""
    seam_id: str | None = None
    task_id: str | None = None
    created_at_ms: float = 0.0
    idempotency_key: str | None = None
    evidence_id: str | None = None

    def __post_init__(self):
        if not self.message_id:
            object.__setattr__(self, "message_id", new_message_id())

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract,
            "version": self.version,
            "payload": dict(self.payload),
            "message_id": self.message_id,
            "trace_key": self.trace_key,
            "seam_id": self.seam_id,
            "task_id": self.task_id,
            "producer": self.producer,
            "created_at_ms": self.created_at_ms,
            "idempotency_key": self.idempotency_key,
            "evidence_id": self.evidence_id,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Message":
        return cls(
            contract=d["contract"],
            version=d["version"],
            payload=dict(d.get("payload", {})),
            producer=d["producer"],
            trace_key=d["trace_key"],
            message_id=d.get("message_id") or new_message_id(),
            seam_id=d.get("seam_id"),
            task_id=d.get("task_id"),
            created_at_ms=d.get("created_at_ms", 0.0),
            idempotency_key=d.get("idempotency_key"),
            evidence_id=d.get("evidence_id"),
        )


def make_message(
    contract: str,
    version: str,
    payload: dict[str, Any],
    *,
    producer: str,
    trace_key: str,
    seam_id: str | None = None,
    task_id: str | None = None,
    created_at_ms: float = 0.0,
    idempotency_key: str | None = None,
    evidence_id: str | None = None,
) -> Message:
    return Message(
        contract=contract,
        version=version,
        payload=dict(payload),
        producer=producer,
        trace_key=trace_key,
        seam_id=seam_id,
        task_id=task_id,
        created_at_ms=created_at_ms,
        idempotency_key=idempotency_key,
        evidence_id=evidence_id,
    )
