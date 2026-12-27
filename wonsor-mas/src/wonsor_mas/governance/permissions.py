"""表 7-1 权限分级矩阵（L0–L4）。

能力令牌（capability）是机器可校验的动作集合：
- collect 采集；judge 判定；train_use 训练用；readonly 只读
- attribute 归因；suggest 建议；write_within_limits 限幅内写；migrate_window 窗口迁移
- schedule_suggest 排程建议；schedule_execute 排程执行；train 训练；reconstruct 重构
- author_report 成文；validate 校验；health_check 体检；version_decision 版本决定

L4 属于离线/影子环境（不进产线）：训练、重构、版本决定等离线性能力固定以 L4 校验。
"""
from __future__ import annotations

from ..core.errors import PermissionDeniedError

LEVELS = ("L0", "L1", "L2", "L3", "L4")

# 表 7-1：行=子智能体，列=权限等级（L0..L4）
PERMISSION_TABLE: dict[str, dict[str, tuple[str, ...]]] = {
    "SA-01": {lv: ("collect",) for lv in LEVELS},
    "SA-02": {
        "L0": (),
        "L1": ("judge",),
        "L2": ("judge",),
        "L3": ("judge",),
        "L4": ("train_use",),
    },
    "SA-03": {
        "L0": ("readonly",),
        "L1": ("attribute",),
        "L2": ("attribute",),
        "L3": ("attribute",),
        "L4": ("readonly",),
    },
    "SA-04": {
        "L0": (),
        "L1": ("suggest",),
        "L2": ("suggest", "write_within_limits"),
        "L3": ("suggest", "write_within_limits", "migrate_window"),
        "L4": (),
    },
    "SA-05": {
        "L0": ("readonly",),
        "L1": ("readonly",),
        "L2": ("schedule_suggest",),
        "L3": ("schedule_suggest", "schedule_execute"),
        "L4": ("train", "reconstruct"),
    },
    "SA-06": {
        "L0": ("readonly",),
        "L1": ("author_report",),
        "L2": ("author_report",),
        "L3": ("author_report",),
        "L4": ("readonly",),
    },
    "SA-07": {lv: ("validate",) for lv in LEVELS},
    "SA-08": {
        "L0": ("health_check",),
        "L1": ("health_check",),
        "L2": ("health_check",),
        "L3": ("health_check",),
        "L4": ("version_decision",),
    },
}

# 离线/影子环境专属能力，固定以 L4 校验
OFFLINE_CAPABILITIES = {"train", "reconstruct", "version_decision", "train_use"}

# 列语义（文档口径），用于审计与文档生成
LEVEL_SEMANTICS = {
    "L0": "观测：检测只记录只提示；调参只读观测回放（默认，不写）",
    "L1": "建议：检测判定写回 QMS；调参只给建议、人工执行（不自动写）",
    "L2": "受控自动：检测人签认后复检打标剔除；调参限幅内自动写（功率≤5%、焊速≤3%）",
    "L3": "窗口迁移：检测指定工况自动回调；调参批次级窗口迁移（单次≤5%、累计≤8%）",
    "L4": "离线/影子：训练与重构（独立环境不接产线，产出物评审后按 L1/L2/L3 上线）",
}


class PermissionMatrix:
    def __init__(self, table: dict[str, dict[str, tuple[str, ...]]] | None = None):
        self.table = table or PERMISSION_TABLE

    def capabilities(self, agent: str, level: str) -> frozenset[str]:
        if level not in LEVELS:
            raise ValueError(f"未知权限等级: {level}")
        if agent not in self.table:
            raise PermissionDeniedError(f"未知子智能体: {agent}")
        return frozenset(self.table[agent].get(level, ()))

    def allowed(self, agent: str, level: str, capability: str) -> bool:
        try:
            return capability in self.capabilities(agent, level)
        except (PermissionDeniedError, ValueError):
            return False

    def require(self, agent: str, level: str, capability: str) -> None:
        if not self.allowed(agent, level, capability):
            raise PermissionDeniedError(
                f"权限拒绝：{agent} 在 {level} 不具备能力 {capability}"
            )

    def level_for_capability(self, capability: str, production_level: str) -> str:
        return "L4" if capability in OFFLINE_CAPABILITIES else production_level

    def describe(self) -> dict[str, dict[str, list[str]]]:
        return {
            agent: {lv: list(caps) for lv, caps in levels.items()}
            for agent, levels in self.table.items()
        }
