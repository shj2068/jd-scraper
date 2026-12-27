"""自进化离线预算（独立于表 4-4 主预算六档，不修改 core.budget.BUDGET_SPECS）。"""
from __future__ import annotations

from ..core.budget import BudgetSpec

OFFLINE_BUDGET_NAME = "策略自进化（离线）"

OFFLINE_BUDGET_SPECS: dict[str, BudgetSpec] = {
    OFFLINE_BUDGET_NAME: BudgetSpec(
        name=OFFLINE_BUDGET_NAME,
        max_latency_ms=1_800_000.0,
        max_model_calls=4,
        max_compute_pct=10.0,
        count_tools_against_calls=False,
        description="策略自进化（离线）30 min；模型调用 ≤4 次；GPU 10%；可降级不阻断主线",
    ),
}
