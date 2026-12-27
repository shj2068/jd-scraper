"""冲突仲裁（表 4-3）：确定性规则，不是模型判断。"""
from __future__ import annotations

from typing import Any

from ..agents.sa05_calibration import plan_exploration_windows
from ..core.errors import ConclusionOverrideError


def can_tune(attribution: dict[str, Any] | None) -> tuple[bool, str]:
    """非参数原因未排除前禁调参；检测不可信禁调参。"""
    if not attribution:
        return True, ""
    if attribution.get("detection_untrusted") or attribution.get("category") == "detection":
        return False, "detection_untrusted"
    if not attribution.get("is_parameter"):
        return False, f"non_parameter_cause:{attribution.get('category')}"
    return True, ""


def reconcile_report(attribution: dict[str, Any] | None, report_verdict: Any) -> None:
    """SA-06 不得改写 SA-03 的结构化结论：不一致直接拒绝。"""
    if not attribution:
        return
    structured = attribution.get("verdict")
    if report_verdict is not None and structured is not None and report_verdict != structured:
        raise ConclusionOverrideError(
            f"SA-06 报告结论（{report_verdict}）与 SA-03 结构化结论（{structured}）不一致"
        )


def resolve_exploration_priority(available_windows: list[dict[str, Any]], total_tests: int,
                                 focus: dict[str, Any] | None = None) -> dict[str, Any]:
    """探索试验仅在换班/首件/停机前窗口可排；量产高峰排队；配额 ≤15%。"""
    return plan_exploration_windows(available_windows, total_tests, focus=focus)


def serialize_write(app_bus, seam_id: str, idempotency_key: str, perform):
    """两写任务串行（写总线串行 + 幂等键），不合并写入。"""
    return app_bus.execute_write(seam_id, idempotency_key, perform)
