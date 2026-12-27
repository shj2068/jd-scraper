"""合并评审版 V2.0 三条红线（硬约束）。

R-1 进化只在离线与影子环境：SA-05 无产线写权限，上线参数变更须评审与双签。
R-2 检测偏差未校正前禁止闭环：外环金相校准，|b| > 0.1 mm 冻结闭环。
R-3 参数相对基线累计偏移达 ±8% 必须人工复位并复核。
"""
from __future__ import annotations

from ..core.errors import PermissionDeniedError

BIAS_LIMIT_MM = 0.1
CUMULATIVE_OFFSET_LIMIT_PCT = 8.0

# 相对基线按比例计量的参数维度
PCT_DIMS = ("power_kw", "speed_m_per_min", "gas_flow_lpm")

# 红线一：仅离线/影子环境运行、绝不允许触达产线写通道的子智能体
OFFLINE_ONLY_AGENTS = frozenset({"SA-05"})
LINE_WRITE_ACTIONS = frozenset({"parameter_write", "write_line", "apply_params", "plc_write"})
# 红线一在自进化上的延伸：提示词/策略版本发布只能在离线/影子的 SA-05 执行
EVOLUTION_WRITE_ACTIONS = frozenset({"prompt_publish", "policy_publish"})


def bias_exceeded(bias_mm: float | None) -> bool:
    return bias_mm is not None and abs(float(bias_mm)) > BIAS_LIMIT_MM


def cumulative_exceeded(offset_pct: float | None) -> bool:
    return offset_pct is not None and abs(float(offset_pct)) >= CUMULATIVE_OFFSET_LIMIT_PCT


def assert_offline_evolution(agent_id: str, action: str) -> None:
    """红线一闸门：离线子智能体不得触碰产线写动作；在线子体不得发布提示词/策略。"""
    if agent_id in OFFLINE_ONLY_AGENTS and action in LINE_WRITE_ACTIONS:
        raise PermissionDeniedError(
            f"红线一：{agent_id} 属于离线/影子环境，禁止执行产线写动作 {action}"
        )
    if action in EVOLUTION_WRITE_ACTIONS and agent_id not in OFFLINE_ONLY_AGENTS:
        raise PermissionDeniedError(
            f"红线一：提示词/策略版本只能在离线/影子环境由 SA-05 发布，{agent_id} 禁止动作 {action}"
        )


def cumulative_offsets(params: dict[str, float], baseline: dict[str, float]) -> dict[str, float]:
    """返回各百分比维度相对基线的累计偏移（%）；非百分比维度返回绝对偏移（mm 等）。"""
    out: dict[str, float] = {}
    for dim, value in params.items():
        base = baseline.get(dim)
        if base in (None, 0):
            if dim in baseline:
                out[dim] = float(value) - float(base)
            continue
        out[dim] = (float(value) - float(base)) / abs(float(base)) * 100.0
    return out


def check_redlines_on_result(bias_mm: float | None) -> list[str]:
    """对单条 weld.result 触发的红线检查，返回触发的红线说明列表。"""
    hits: list[str] = []
    if bias_exceeded(bias_mm):
        hits.append(
            f"红线二：检测偏差 |b|={abs(float(bias_mm)):.3f} mm > {BIAS_LIMIT_MM} mm，冻结闭环"
        )
    return hits
