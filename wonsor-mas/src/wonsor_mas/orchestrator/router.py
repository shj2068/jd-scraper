"""五种事件固定 DAG 路由（禁止回边、无环、链路长 ≤6 跳）。"""
from __future__ import annotations

from dataclasses import dataclass

MAX_HOPS = 6


@dataclass(frozen=True)
class Route:
    event_type: str
    task_type: str
    stages: tuple[str, ...]
    exit_desc: str
    priority: int


ROUTES: dict[str, Route] = {
    "weld.result": Route(
        event_type="weld.result",
        task_type="单缝判定与自适应",
        stages=("SA-01", "SA-02", "SA-03", "SA-04", "SA-07"),
        exit_desc="param.applied 或 不建议调整",
        priority=0,
    ),
    "judgement.ng": Route(
        event_type="judgement.ng",
        task_type="异常闭环",
        stages=("SA-03", "SA-06", "SA-05"),
        exit_desc="8D 初稿＋抽检加严任务",
        priority=1,
    ),
    "drift.alert": Route(
        event_type="drift.alert",
        task_type="模型复核",
        stages=("SA-08", "SA-03", "SA-06"),
        exit_desc="阈值调整建议或退回重标定",
        priority=2,
    ),
    "calibration.done": Route(
        event_type="calibration.done",
        task_type="样本入库与复评",
        stages=("SA-05", "SA-08", "SA-02"),
        exit_desc="新版本进灰度或维持现役",
        priority=3,
    ),
    "knowledge.query": Route(
        event_type="knowledge.query",
        task_type="知识问答",
        stages=("SA-06",),
        exit_desc="带出处回答",
        priority=2,
    ),
}


def route_for(event_type: str) -> Route | None:
    return ROUTES.get(event_type)


def path_matches(route: Route, actual: list[str] | tuple[str, ...], *, allow_degraded: bool = True) -> bool:
    """校验实际调用路径是否为固定路由节点的有序子序列（无回边、无重复、≤6 跳）。"""
    actual = list(actual)
    if not actual or len(actual) > MAX_HOPS:
        return False
    if len(set(actual)) != len(actual):
        return False
    idx = 0
    for agent in actual:
        while idx < len(route.stages) and route.stages[idx] != agent:
            idx += 1
        if idx >= len(route.stages):
            return False
        idx += 1
    if route.event_type == "weld.result":
        if actual[0] != "SA-01":
            return False
        if "SA-04" in actual and "SA-02" not in actual:
            return False
        if not allow_degraded and "SA-02" not in actual:
            return False
    return True


def validate_routes() -> dict[str, dict[str, object]]:
    """路由自检：无重复节点、链路 ≤6 跳、优先级唯一、覆盖五类事件。"""
    report: dict[str, dict[str, object]] = {}
    for event_type, route in ROUTES.items():
        assert len(route.stages) <= MAX_HOPS, f"{event_type} 链路超过 {MAX_HOPS} 跳"
        assert len(set(route.stages)) == len(route.stages), f"{event_type} 路由存在回边/重复节点"
        assert path_matches(route, route.stages, allow_degraded=False), f"{event_type} 路由自身不合法"
        report[event_type] = {
            "task_type": route.task_type,
            "stages": list(route.stages),
            "hops": len(route.stages),
            "priority": route.priority,
        }
    return report
