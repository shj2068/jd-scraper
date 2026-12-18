"""表 4-4 时延 / 模型调用 / 算力预算与超限中止。"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .errors import BudgetExceeded


@dataclass(frozen=True)
class BudgetSpec:
    name: str
    max_latency_ms: float
    max_model_calls: int
    max_compute_pct: float
    count_tools_against_calls: bool = False
    description: str = ""


# 《总体架构设计说明书》V3.0 表 4-4
BUDGET_SPECS: dict[str, BudgetSpec] = {
    "单缝判定": BudgetSpec(
        "单缝判定", 200.0, 0, 30.0, False,
        "单缝判定 200 ms P95；模型调用 0 次；单核 30% 峰值",
    ),
    "缝间自适应": BudgetSpec(
        "缝间自适应", 5_000.0, 0, 50.0, False,
        "缝间自适应 5 s；模型调用 0 次（含响应面查询）；单核 50% 峰值含响应面",
    ),
    "归因诊断": BudgetSpec(
        "归因诊断", 480_000.0, 6, 20.0, True,
        "归因诊断 8 min；模型调用 ≤6 次（含工具）；GPU 20%",
    ),
    "8D成文": BudgetSpec(
        "8D成文", 600_000.0, 4, 10.0, True,
        "8D 成文 10 min；模型调用 ≤4 次；GPU 10%",
    ),
    "批次探索排程": BudgetSpec(
        "批次探索排程", 1_800_000.0, 2, 0.0, False,
        "批次探索排程 30 min；模型调用 ≤2 次；夜间批处理",
    ),
    "知识问答": BudgetSpec(
        "知识问答", 20_000.0, 2, 0.0, True,
        "知识问答 20 s；模型调用 ≤2 次（含工具）；按需",
    ),
}


def get_spec(name: str) -> BudgetSpec:
    if name not in BUDGET_SPECS:
        raise KeyError(f"未知预算规格: {name}")
    return BUDGET_SPECS[name]


@dataclass
class BudgetUsage:
    latency_ms: float = 0.0
    calls: int = 0
    compute_peak_pct: float = 0.0
    events: list[str] = field(default_factory=list)


class Budget:
    """一次任务阶段的预算账本。超限即抛 BudgetExceeded，由编排器中止并标注降级。"""

    def __init__(self, spec: BudgetSpec | str, overrides: dict | None = None):
        if isinstance(spec, str):
            spec = get_spec(spec)
        self.spec = spec
        ov = overrides or {}
        self.max_latency_ms = float(ov.get("max_latency_ms", spec.max_latency_ms))
        self.max_model_calls = int(ov.get("max_model_calls", spec.max_model_calls))
        self.max_compute_pct = float(ov.get("max_compute_pct", spec.max_compute_pct))
        self.usage = BudgetUsage()
        self._lock = threading.Lock()

    # -- 计费 --------------------------------------------------------------
    def charge_latency(self, ms: float, note: str = "") -> None:
        with self._lock:
            self.usage.latency_ms += float(ms)
            self.usage.events.append(f"latency+{ms}ms {note}".strip())
            if self.usage.latency_ms > self.max_latency_ms:
                raise BudgetExceeded(
                    self.spec.name, "latency",
                    round(self.usage.latency_ms, 3), self.max_latency_ms,
                )

    def charge_call(self, kind: str = "model", note: str = "") -> None:
        """计一次模型/工具调用。工具是否计入由规格的 count_tools_against_calls 决定。"""
        if kind == "tool" and not self.spec.count_tools_against_calls:
            with self._lock:
                self.usage.events.append(f"tool-call(uncounted) {note}".strip())
            return
        with self._lock:
            self.usage.calls += 1
            self.usage.events.append(f"call[{kind}]+1 {note}".strip())
            if self.usage.calls > self.max_model_calls:
                raise BudgetExceeded(
                    self.spec.name, f"{kind}_calls",
                    self.usage.calls, self.max_model_calls,
                )

    def observe_compute(self, pct: float, note: str = "") -> None:
        """记录算力占用峰值。算力为观测项：超过上限时同样中止，避免静默超配。"""
        with self._lock:
            self.usage.compute_peak_pct = max(self.usage.compute_peak_pct, float(pct))
            if self.max_compute_pct > 0 and pct > self.max_compute_pct:
                raise BudgetExceeded(
                    self.spec.name, "compute",
                    pct, self.max_compute_pct,
                )

    def snapshot(self) -> dict:
        return {
            "spec": self.spec.name,
            "latency_ms": round(self.usage.latency_ms, 3),
            "latency_limit_ms": self.max_latency_ms,
            "calls": self.usage.calls,
            "calls_limit": self.max_model_calls,
            "compute_peak_pct": self.usage.compute_peak_pct,
            "compute_limit_pct": self.max_compute_pct,
        }
