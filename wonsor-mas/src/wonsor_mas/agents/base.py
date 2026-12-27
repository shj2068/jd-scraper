"""子智能体基类与统一返回结构。

八个子智能体各自回答一个核心问题（架构文档表 3-1）：
SA-01 流齐不齐准不准 / SA-02 是否合格 / SA-03 为什么 / SA-04 怎么调 /
SA-05 模型还准吗下一批怎么试 / SA-06 怎么让人看懂、怎么沉淀 /
SA-07 这本能不能放行 / SA-08 数据与模型健康吗。
子智能体之间不直接调用，只通过契约消息与共享记忆交互。
"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class AgentUnavailableError(RuntimeError):
    """子智能体失联/不可用（由编排器降级处理）。"""


@dataclass
class AgentResult:
    status: str = "ok"  # ok | denied | error
    outputs: dict[str, Any] = field(default_factory=dict)
    messages: list[Any] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    degraded: bool = False
    annotation: str | None = None


class SubAgent(ABC):
    agent_id: str = ""
    name: str = ""
    question: str = ""
    nominal_latency_ms: float = 0.0
    gpu_pct: float = 0.0
    uses_llm: bool = False
    version: str = "3.0.0"

    def __init__(self, world):
        self.world = world

    @property
    def clock(self):
        return self.world.clock

    @abstractmethod
    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        ...

    def policy_value(self, slot_id: str, default, *, min_value=None, max_value=None,
                     integer: bool = False):
        """读取现役策略值；未启用进化、读取失败或非法值时安全回退默认并按需钳制。"""
        policies = getattr(self.world, "policies", None)
        if policies is None:
            return default
        try:
            raw = policies.value(slot_id, default)
        except Exception:  # noqa: BLE001
            return default
        if raw is None or isinstance(raw, bool):
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            return default
        if not math.isfinite(value):
            return default
        if integer:
            if not value.is_integer():
                return default
            ivalue = int(value)
            if min_value is not None:
                ivalue = max(int(min_value), ivalue)
            if max_value is not None:
                ivalue = min(int(max_value), ivalue)
            return ivalue
        if min_value is not None:
            value = max(float(min_value), value)
        if max_value is not None:
            value = min(float(max_value), value)
        return value

    def note_task_evidence(self, ctx: dict[str, Any] | None, key: str, data: dict[str, Any]) -> None:
        """向自进化引擎登记本任务的轻量被动证据（仅内存，不进入产线输出）。"""
        evolution = getattr(self.world, "evolution", None)
        if evolution is None or not isinstance(ctx, dict) or not key:
            return
        task_id = ctx.get("task_id")
        if not task_id:
            return
        try:
            evolution.note_task_evidence(str(task_id), key, data)
        except Exception:  # noqa: BLE001
            pass

    def describe(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "name": self.name,
            "question": self.question,
            "nominal_latency_ms": self.nominal_latency_ms,
            "gpu_pct": self.gpu_pct,
            "uses_llm": self.uses_llm,
            "version": self.version,
        }
