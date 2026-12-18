"""审计四要素与统一 trace 键。

每个结论必须绑定：产出子体 + 生效契约版本 + 证据编号 + 执行时刻。
缺任一要素的结论视为无效，不得写入共享记忆。
统一 trace 键 = seam_id + task_id；一次判定一份链路快照。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.errors import InvalidConclusionError
from ..core.ids import make_trace_key

REQUIRED_ELEMENTS = ("producer", "contract_version", "evidence_id", "executed_at_ms")


@dataclass(frozen=True)
class Conclusion:
    producer: str
    contract_version: str
    evidence_id: str
    executed_at_ms: float | None
    trace_key: str
    payload: dict[str, Any] = field(default_factory=dict)

    def missing_elements(self) -> list[str]:
        missing: list[str] = []
        if not self.producer:
            missing.append("producer")
        if not self.contract_version:
            missing.append("contract_version")
        if not self.evidence_id:
            missing.append("evidence_id")
        if self.executed_at_ms is None or self.executed_at_ms == "":
            missing.append("executed_at_ms")
        return missing

    def is_valid(self) -> bool:
        return not self.missing_elements()

    def four_elements(self) -> dict[str, Any]:
        return {
            "producer": self.producer,
            "contract_version": self.contract_version,
            "evidence_id": self.evidence_id,
            "executed_at_ms": self.executed_at_ms,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.four_elements(),
            "trace_key": self.trace_key,
            "payload": dict(self.payload),
        }


def validate_conclusion(conclusion: Conclusion) -> None:
    missing = conclusion.missing_elements()
    if missing:
        raise InvalidConclusionError(
            f"结论四要素不全，缺 {missing}，不得写入档案: producer={conclusion.producer!r}"
        )


def make_conclusion(
    payload: dict[str, Any],
    *,
    producer: str,
    contract_version: str,
    evidence_id: str,
    executed_at_ms: float | None,
    trace_key: str,
) -> Conclusion:
    c = Conclusion(
        producer=producer,
        contract_version=contract_version,
        evidence_id=evidence_id,
        executed_at_ms=executed_at_ms,
        trace_key=trace_key,
        payload=dict(payload),
    )
    validate_conclusion(c)
    return c


def trace_for(seam_id: str | None, task_id: str) -> str:
    return make_trace_key(seam_id, task_id)
