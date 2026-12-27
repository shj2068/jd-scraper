"""SA-05 标定与试验（离线/小时–天，L2 排程建议 / L3 排程执行 / L4 训练与重构）。

- 唯一模型仓库写者（发布新版本，初始 shadow，不直接激活）；
- 离线/影子环境运行，红线一：无产线写权限（绝不触达参数写入工具/PLC）；
- 探索试验配额 ≤15%，只允许在换班/首件/停机前窗口进行，量产高峰排队；
- 标定分层齐备性：每个 材料×板厚×接头 层 ≥30 条、总量 ≥300 条；
- 金相回标由人工触发（metallography_entry 工具，金相切片是唯一真值）。
"""
from __future__ import annotations

import math
from typing import Any

from ..core.errors import NoActiveModelError
from ..core.ids import new_evidence_id
from .base import AgentResult, SubAgent

CALIBRATION_LAYER_MIN = 30
CALIBRATION_TOTAL_MIN = 300
EXPLORATION_QUOTA = 0.15
EXPLORATION_WINDOW_KINDS = ("shift_change", "first_piece", "planned_shutdown")


def _normalize_quota(quota: Any) -> float:
    """安全配额：非法/非有限值回退默认，负值归零，上界永久 ≤15%。"""
    if quota is None or isinstance(quota, bool):
        return EXPLORATION_QUOTA
    try:
        value = float(quota)
    except (TypeError, ValueError, OverflowError):
        return EXPLORATION_QUOTA
    if not math.isfinite(value):
        return EXPLORATION_QUOTA
    return min(EXPLORATION_QUOTA, max(0.0, value))


def plan_exploration_windows(available_windows: list[dict[str, Any]], total_tests: int,
                             focus: dict[str, Any] | None = None,
                             quota: Any = None) -> dict[str, Any]:
    """探索试验排程：配额 ≤15%，仅换班/首件/停机前窗口可排，量产高峰排队。"""
    total_tests = max(0, int(total_tests))
    effective = EXPLORATION_QUOTA if quota is None else _normalize_quota(quota)
    max_explore = int(total_tests * effective + 1e-9)
    remaining = max_explore
    scheduled: list[dict[str, Any]] = []
    queued: list[dict[str, Any]] = []
    for w in available_windows or []:
        cap = max(0, int(w.get("capacity", 0) or 0))
        kind = w.get("kind", "production_peak")
        entry = {"window_id": w.get("window_id"), "kind": kind, "capacity": cap}
        if kind not in EXPLORATION_WINDOW_KINDS:
            queued.append({**entry, "tests": cap, "reason": "production_peak_queued"})
            continue
        take = min(cap, remaining)
        if take > 0:
            scheduled.append({
                **entry, "tests": take, "purpose": "exploration",
                "confirm_required": True,
            })
            remaining -= take
        if cap - take > 0:
            queued.append({**entry, "tests": cap - take, "reason": "quota_exhausted"})
    used = max_explore - remaining
    ratio = round(used / total_tests, 4) if total_tests > 0 else 0.0
    return {
        "scheduled": scheduled,
        "queued": queued,
        "exploration_tests": used,
        "exploration_ratio": ratio,
        "quota": effective,
        "total_tests": total_tests,
        "focus": focus or {},
        "needs_review": True,
        "needs_double_sign": True,
    }


class SA05Calibration(SubAgent):
    agent_id = "SA-05"
    name = "标定与试验"
    question = "模型还准吗，下一批怎么试"
    nominal_latency_ms = 1500.0
    gpu_pct = 0.0
    uses_llm = False

    def __init__(self, world):
        super().__init__(world)
        self.sampling_plans: list[dict[str, Any]] = []
        self.schedule_plans: list[dict[str, Any]] = []

    def _exploration_quota(self) -> float:
        return float(self.policy_value(
            "policy:SA-05:exploration_quota",
            EXPLORATION_QUOTA,
            min_value=0.0,
            max_value=EXPLORATION_QUOTA,
        ))

    # ------------------------------------------------------------------ 分发
    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        kind = task_input.get("kind")
        trace_key = ctx.get("trace_key", "")
        if kind == "sampling_adjust":
            return self._handle_sampling_adjust(task_input, ctx)
        if kind == "schedule_plan":
            if not self.world.has("SA-05", "schedule_suggest"):
                return AgentResult(status="denied", annotation="权限拒绝：SA-05 不具备排程建议能力")
            plan = self.build_plan(
                task_input.get("windows", []),
                int(task_input.get("total_tests", 0)),
                focus=task_input.get("focus"),
            )
            self.schedule_plans.append(plan)
            self.note_task_evidence(ctx, "sa05", {
                "quota": plan["quota"],
                "exploration_tests": plan["exploration_tests"],
                "exploration_ratio": plan["exploration_ratio"],
                "scheduled_count": len(plan["scheduled"]),
                "window_ids": [w.get("window_id") for w in plan["scheduled"]],
                "needs_review": bool(plan["needs_review"]),
                "needs_double_sign": bool(plan["needs_double_sign"]),
            })
            return AgentResult(outputs={"schedule_plan": plan})
        if kind == "publish_model":
            try:
                stored = self.publish_model_candidate(task_input["bundle"])
            except Exception as exc:  # noqa: BLE001
                return AgentResult(status="error", annotation=f"模型发布失败：{exc}")
            return AgentResult(outputs={"published": stored["version"], "status": stored["status"]})
        if kind == "metallography":
            res = self.world.tools.invoke(
                "metallography_entry", "SA-05", task_input, trace_key=trace_key, budget=ctx.get("budget"),
            )
            if not res.ok:
                return AgentResult(status="error", annotation=f"金相录入失败：{res.error}")
            return AgentResult(outputs={"metallography": res.data})
        return AgentResult(status="error", annotation=f"SA-05 未知任务类型: {kind}")

    # ------------------------------------------------------------ 抽检加严
    def _handle_sampling_adjust(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        if not (
            self.world.has("SA-05", "schedule_suggest")
            or self.world.has("SA-05", "schedule_execute")
        ):
            return AgentResult(status="denied", annotation="权限拒绝：SA-05 在当前等级不具备排程建议能力")
        attribution = task_input.get("attribution") or {}
        category = attribution.get("category", "unknown")
        daily = int(task_input.get("daily_tests", 50) or 50)
        extra = max(5, int(round(daily * 0.2)))
        causes = attribution.get("root_causes") or []
        plan = {
            "action": "抽检加严",
            "trigger_seam_id": task_input.get("seam_id"),
            "cause_category": category,
            "daily_tests": daily,
            "extra_tests": extra,
            "scope": "同工况（材料×板厚×接头）连续加严抽检，并做金相回标",
            "basis": causes[0].get("cause") if causes else "",
            "at_ms": self.clock.now_ms(),
        }
        self.sampling_plans.append(plan)
        return AgentResult(outputs={"sampling_plan": plan})

    # ------------------------------------------------------------ 探索排程
    def build_plan(self, available_windows: list[dict[str, Any]], total_tests: int,
                   focus: dict[str, Any] | None = None,
                   quota: Any = None) -> dict[str, Any]:
        effective = self._exploration_quota() if quota is None else quota
        return plan_exploration_windows(
            available_windows, total_tests, focus=focus, quota=effective,
        )

    # ------------------------------------------------------------ 标定分层
    def calibration_gaps(self) -> dict[str, Any]:
        contexts = []
        for card in self.world.cards.all_active():
            tags = {
                "material": card["material"],
                "thickness_mm": card["thickness_mm"],
                "joint_type": card["joint_type"],
                "equipment_state": "normal",
            }
            n = len(self.world.experiments.samples_for(tags))
            contexts.append({
                "material": card["material"],
                "thickness_mm": card["thickness_mm"],
                "joint_type": card["joint_type"],
                "count": n,
                "gap": max(0, CALIBRATION_LAYER_MIN - n),
            })
        total = self.world.experiments.sample_count()
        return {
            "contexts": contexts,
            "total_samples": total,
            "total_gap": max(0, CALIBRATION_TOTAL_MIN - total),
            "layer_min": CALIBRATION_LAYER_MIN,
            "total_min": CALIBRATION_TOTAL_MIN,
        }

    # ------------------------------------------------------------ 模型发布
    def publish_model_candidate(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """发布候选模型版本（唯一写者 SA-05；离线/影子能力）。初始状态 shadow，不激活。"""
        if not (
            self.world.has("SA-05", "train")
            or self.world.has("SA-05", "reconstruct")
        ):
            return {"error": "权限拒绝：SA-05 不具备离线训练/重构能力"}
        return self.world.models.publish(bundle, writer="SA-05")

    def record_metallography(self, seam_id: str, data: dict[str, Any], *,
                             evidence_id: str | None = None,
                             trace_key: str = "") -> Any:
        args = {
            "seam_id": seam_id,
            "data": dict(data),
            "evidence_id": evidence_id or new_evidence_id(),
            "executed_at_ms": self.clock.now_ms(),
            "trace_key": trace_key,
        }
        return self.world.tools.invoke("metallography_entry", "SA-05", args, trace_key=trace_key)
