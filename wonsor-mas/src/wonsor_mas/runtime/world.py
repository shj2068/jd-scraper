"""系统运行时世界（SystemWorld）：把时钟、审计、权限、契约、五类共享记忆、总线、工具与模型装在一起。"""
from __future__ import annotations

from typing import Any

from ..bus.app_bus import AppBus
from ..bus.audit_stream import AuditStream
from ..bus.event_bus import EventBus
from ..bus.heartbeat import HeartbeatMonitor
from ..contracts import ContractRegistry
from ..core.clock import Clock
from ..governance.auth import ApprovalService
from ..governance.permissions import LEVELS, PermissionMatrix
from ..memory.experiment_library import ExperimentLibrary, SurfaceValidity
from ..memory.failure_modes import FailureModeLibrary
from ..memory.model_repo import ModelRepository
from ..memory.process_cards import ProcessCardRepository
from ..memory.weld_archive import WeldArchive
from ..models.llm import DeterministicLLM
from ..tools.registry import ToolRegistry


class SystemWorld:
    """八个子智能体共享的运行时上下文（只做依赖聚合，不承载业务规则）。"""

    def __init__(self, clock: Clock | None = None, *, level: str = "L2"):
        if level not in LEVELS:
            raise ValueError(f"未知权限等级: {level}")
        self.clock = clock or Clock()
        self.audit = AuditStream(self.clock)
        self.permissions = PermissionMatrix()
        self.level = level
        self.registry = ContractRegistry()
        # 五类共享记忆
        self.archive = WeldArchive()
        self.experiments = ExperimentLibrary()
        self.failure_modes = FailureModeLibrary()
        self.cards = ProcessCardRepository()
        self.models = ModelRepository(self.clock)
        self.surfaces = SurfaceValidity(self.clock)
        # 治理、模型与基础设施
        self.approvals = ApprovalService(self.clock)
        self.llm = DeterministicLLM(self.clock)
        self.tools = ToolRegistry(self.clock, self.audit)
        self.app_bus = AppBus(self.clock)
        self.event_bus = EventBus(self.clock)
        self.heartbeats = HeartbeatMonitor(self.clock)
        self.guardian: Any = None
        self.plant: Any = None
        self.sensor_profiles: list[dict[str, Any]] = []
        # 自进化只读视图与引擎（未启用时保持 None，在线子体回退内置常量/内联提示词）
        self.prompts: Any = None
        self.policies: Any = None
        self.evolution: Any = None

    def set_level(self, level: str) -> None:
        if level not in LEVELS:
            raise ValueError(f"未知权限等级: {level}")
        self.level = level

    def has(self, agent_id: str, capability: str) -> bool:
        lv = self.permissions.level_for_capability(capability, self.level)
        return self.permissions.allowed(agent_id, lv, capability)

    def require(self, agent_id: str, capability: str) -> None:
        lv = self.permissions.level_for_capability(capability, self.level)
        self.permissions.require(agent_id, lv, capability)
