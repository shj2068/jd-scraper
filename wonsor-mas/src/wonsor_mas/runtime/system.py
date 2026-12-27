"""系统装配门面（MASSystem）：把运行时世界、产线替身、八个子智能体与编排器装成可直接驱动的入口。

集成测试、演示脚本与验收工具都通过本类驱动整套系统，不直接操作内部对象。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agents import (
    SA01Perception, SA02Judgement, SA03Attribution, SA04Tuning,
    SA05Calibration, SA06Reporting, SA07Guardian, SA08Governance,
)
from ..core.clock import Clock
from ..evolution import EvolutionEngine, EvolutionStore
from ..orchestrator import Orchestrator, TaskRecord
from ..tools.implementations import register_default_tools
from . import bootstrap
from .observation import make_observation
from .plant import PlantController
from .world import SystemWorld

AGENT_IDS: tuple[str, ...] = (
    "SA-01", "SA-02", "SA-03", "SA-04", "SA-05", "SA-06", "SA-07", "SA-08",
)


class MASSystem:
    def __init__(
        self,
        *,
        level: str = "L2",
        seed_demo: bool = True,
        auto_confirm: bool = True,
        evolution_enabled: bool = True,
        evolution_dir: str | Path | None = None,
        auto_promote: bool = False,
        auto_trigger: bool = True,
    ):
        self.clock = Clock()
        self.world = SystemWorld(self.clock, level=level)
        self.plant = PlantController(self.clock)
        self.world.plant = self.plant
        # 自进化：默认内存模式（不落盘）；evolution_enabled=False 时完全不接线以保持生产行为不变
        self.evolution_engine: EvolutionEngine | None = None
        if evolution_enabled:
            self._evolution_store = EvolutionStore(evolution_dir, clock=self.clock)
            self.evolution_engine = EvolutionEngine(
                self.clock,
                store=self._evolution_store,
                audit=self.world.audit,
                approvals=self.world.approvals,
                auto_promote=auto_promote,
                auto_trigger=auto_trigger,
            )
            self.world.evolution = self.evolution_engine
            self.world.prompts = self.evolution_engine.prompts
            self.world.policies = self.evolution_engine.policies
        else:
            self._evolution_store = None
        self.tool_impls = register_default_tools(
            self.world.tools, archive=self.world.archive,
            app_bus=self.world.app_bus, plant=self.plant, clock=self.clock,
        )
        guardian = SA07Guardian(self.world)
        self.world.guardian = guardian
        self.agents: dict[str, Any] = {
            "SA-01": SA01Perception(self.world),
            "SA-02": SA02Judgement(self.world),
            "SA-03": SA03Attribution(self.world),
            "SA-04": SA04Tuning(self.world),
            "SA-05": SA05Calibration(self.world),
            "SA-06": SA06Reporting(self.world),
            "SA-07": guardian,
            "SA-08": SA08Governance(self.world),
        }
        self.orchestrator = Orchestrator(
            self.clock, self.world, self.agents, self.world.event_bus,
            registry=self.world.registry,
        )
        self.orchestrator.auto_confirm = auto_confirm
        if self.evolution_engine is not None:
            self.orchestrator.on_task_complete = self._on_task_complete
            self.world.models.on_rollback = self.evolution_engine.sync_model_bundle_rollback
        self.messages: list[Any] = []
        self.world.event_bus.subscribe(
            "events", self.orchestrator.on_event, subscriber_id="orchestrator",
        )
        self.world.event_bus.subscribe(
            "messages", self._collect_message, subscriber_id="message-collector",
        )
        self.seed_summary: dict[str, int] = bootstrap.seed_all(self.world) if seed_demo else {}

    # ------------------------------------------------------------------ 总线采集
    def _collect_message(self, msg: Any) -> None:
        self.messages.append(msg)

    def _on_task_complete(self, task: TaskRecord) -> None:
        if self.evolution_engine is not None:
            self.evolution_engine.observe_task(task)

    # ------------------------------------------------------------------ 事件提交
    def submit_event(self, event_type: str, payload: dict[str, Any] | None = None, *,
                     event_id: str | None = None, idempotency_key: str | None = None,
                     source: str = "api") -> TaskRecord | None:
        return self.orchestrator.submit(
            event_type, payload, event_id=event_id, idempotency_key=idempotency_key,
            source=source,
        )

    def submit_observation(self, observation: dict[str, Any], **kwargs: Any) -> TaskRecord | None:
        return self.orchestrator.submit(
            "weld.result", {"observation": observation, **kwargs}, source="sensor",
        )

    def run_observation(self, *, auth_token: Any = None, seam_index: int | None = None,
                        budget_overrides: dict[str, Any] | None = None,
                        **obs_kwargs: Any) -> TaskRecord | None:
        """用观测工厂构造一条观测并提交单缝判定链路（可附带鉴权令牌与预算覆盖）。"""
        obs = make_observation(**obs_kwargs)
        extra: dict[str, Any] = {}
        if auth_token is not None:
            extra["auth_token"] = auth_token
        if seam_index is not None:
            extra["seam_index"] = seam_index
        if budget_overrides:
            extra["budget_overrides"] = budget_overrides
        return self.submit_observation(obs, **extra)

    def submit_knowledge_query(self, query: str, requester: str = "operator") -> TaskRecord | None:
        return self.orchestrator.submit(
            "knowledge.query", {"query": query, "requester": requester}, source="human",
        )

    def submit_drift_alert(self, alert: dict[str, Any] | None = None, *,
                           metrics: dict[str, Any] | None = None) -> TaskRecord | None:
        payload: dict[str, Any] = {}
        if alert is not None:
            payload["alert"] = dict(alert)
        else:
            payload["metrics"] = dict(metrics or {})
        return self.orchestrator.submit("drift.alert", payload, source="governance")

    def submit_calibration_done(self, calibration: dict[str, Any],
                                candidate_bundle: dict[str, Any], *,
                                evaluation_samples: list[Any] | None = None) -> TaskRecord | None:
        return self.orchestrator.submit(
            "calibration.done",
            {
                "calibration": dict(calibration),
                "bundle": candidate_bundle,
                "evaluation_samples": list(evaluation_samples or []),
            },
            source="calibration",
        )

    # ------------------------------------------------------------------ 运行控制
    def disable_agent(self, agent_id: str) -> None:
        self.orchestrator.disable_agent(agent_id)

    def enable_agent(self, agent_id: str) -> None:
        self.orchestrator.enable_agent(agent_id)

    def set_bus_offline(self, offline: bool = True) -> None:
        self.world.event_bus.set_offline(offline)

    def restore_bus(self) -> int:
        self.world.event_bus.set_offline(False)
        return self.world.event_bus.drain()

    def set_app_bus_offline(self, offline: bool = True) -> None:
        self.world.app_bus.set_offline(offline)

    def set_level(self, level: str) -> None:
        self.world.set_level(level)

    def set_auto_confirm(self, auto_confirm: bool = True) -> None:
        self.orchestrator.auto_confirm = auto_confirm

    def set_budget_override(self, spec_name: str, overrides: dict[str, Any] | None) -> None:
        self.orchestrator.set_budget_override(spec_name, overrides)

    def grant_token(self, level: str, changes: dict[str, float], signers: Any, *,
                    ttl_ms: float = 600_000.0, seam_id: str | None = None,
                    note: str = ""):
        return self.world.approvals.grant_token(
            level, changes, signers, ttl_ms=ttl_ms, seam_id=seam_id, note=note,
        )

    def manual_reset(self, approver: str, note: str = "") -> None:
        self.world.guardian.manual_reset(approver, note)
        self.agents["SA-04"].apply_manual_reset()

    def confirm_pending_task(self, task_id: str, *, approver: str = "",
                             note: str = "") -> TaskRecord:
        """人工确认 PENDING_HUMAN 的 8D 闭环任务，继续 SA-05 抽检加严排程。"""
        return self.orchestrator.confirm_pending(task_id, approver=approver, note=note)

    def invalidate_surfaces(self, reason: str = "material_change") -> None:
        self.world.surfaces.invalidate(reason)

    def reset_surfaces(self, reason: str = "recalibrated") -> None:
        self.world.surfaces.reset(reason)

    def request_rollback(self, target_version: str | None = None,
                         reason: str = "") -> dict[str, Any]:
        if target_version is None:
            target_version = self.world.models.previous_retained_version()
        if target_version is None:
            raise ValueError("没有可回滚的历史版本")
        return self.world.models.request_rollback(target_version, reason, writer="SA-08")

    # ------------------------------------------------------------------ 自进化门面
    def _require_evolution(self) -> EvolutionEngine:
        if self.evolution_engine is None:
            raise RuntimeError("自进化未启用（evolution_enabled=False）")
        return self.evolution_engine

    def record_feedback(self, kind: str, **payload: Any) -> dict[str, Any]:
        return self._require_evolution().record_feedback(kind, **payload)

    def evolution_tick(self, slots: list[str] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        return self._require_evolution().tick(slots, **kwargs)

    def set_auto_trigger(self, enabled: bool) -> None:
        self._require_evolution().set_auto_trigger(enabled)

    def promote_evolution(self, candidate_id: str, *, token: Any = None,
                          approvers: Any = None) -> dict[str, Any]:
        return self._require_evolution().promote(
            candidate_id, token=token, approvers=approvers,
        )

    def grant_evolution_token(self, slot_id: str, max_delta: float,
                              signers: Any = ("process", "production"), *,
                              subject: str = "prompt", candidate_id: str = "",
                              ttl_ms: float = 600_000.0, note: str = ""):
        return self.world.approvals.grant_evolution_token(
            slot_id, max_delta, signers, subject=subject,
            candidate_id=candidate_id, ttl_ms=ttl_ms, note=note,
        )

    def rollback_evolution(self, slot_id: str | None = None, *, to_version: str | None = None,
                           reason: str = "", approver: str = "SA-08") -> dict[str, Any]:
        return self._require_evolution().rollback(
            slot_id, to_version=to_version, reason=reason, approver=approver,
        )

    def evolution_guard(self, metrics: dict[str, Any] | None = None, *,
                        slot_id: str | None = None, reason: str = "") -> dict[str, Any]:
        return self._require_evolution().guard_after_activate(
            metrics, slot_id=slot_id, reason=reason,
        )

    def evolution_status(self) -> dict[str, Any]:
        if self.evolution_engine is None:
            return {
                "enabled": False,
                "auto_promote": False,
                "auto_trigger": False,
                "auto_trigger_watermarks": {},
                "persistence": {
                    "enabled": False, "directory": "", "tampered": False,
                    "tampered_reason": "", "events": 0, "integrity": True,
                },
                "active": {},
                "feedback_count": 0,
                "candidates_total": 0,
                "manual_queue": [],
                "slots": [],
            }
        return self.evolution_engine.status()

    def evolution_history(self) -> dict[str, Any]:
        if self.evolution_engine is None:
            return {
                "feedback": [], "registry": [], "candidates": [],
                "candidate_order": [], "manual_queue": [], "events": [],
            }
        return self.evolution_engine.history()

    def tool(self, name: str) -> Any:
        if name not in self.tool_impls:
            raise KeyError(f"未知工具实现: {name}")
        return self.tool_impls[name]

    # ------------------------------------------------------------------ 查询
    def messages_of(self, contract: str) -> list[Any]:
        return [m for m in self.messages if getattr(m, "contract", None) == contract]

    def latest_message(self, contract: str) -> Any | None:
        msgs = self.messages_of(contract)
        return msgs[-1] if msgs else None

    def tasks(self) -> list[TaskRecord]:
        return [self.orchestrator.tasks[t] for t in self.orchestrator.task_order]

    def snapshot(self, *, include_evolution: bool = False) -> dict[str, Any]:
        audit = self.world.audit
        snap = {
            "level": self.world.level,
            "tasks_total": len(self.orchestrator.task_order),
            "task_status": self.orchestrator.status_counts(),
            "event_bus": self.world.event_bus.snapshot_stats(),
            "app_bus": self.world.app_bus.snapshot_stats(),
            "audit_records": audit.count(),
            "audit_integrity": audit.verify_integrity(),
            "archive_seams": self.world.archive.count_seams(),
            "experiment_samples": self.world.experiments.sample_count(),
            "model_active": self.world.models.active_version(),
            "frozen": self.world.guardian.is_frozen(),
            "messages": len(self.messages),
        }
        if include_evolution and self.evolution_engine is not None:
            snap["evolution"] = self.evolution_engine.status()
        return snap

    # ------------------------------------------------------------------ 快捷属性
    @property
    def audit(self):
        return self.world.audit

    @property
    def archive(self):
        return self.world.archive

    @property
    def experiments(self):
        return self.world.experiments

    @property
    def failure_modes(self):
        return self.world.failure_modes

    @property
    def cards(self):
        return self.world.cards

    @property
    def models(self):
        return self.world.models

    @property
    def approvals(self):
        return self.world.approvals

    @property
    def guardian(self):
        return self.world.guardian

    @property
    def tools(self):
        return self.world.tools

    @property
    def llm(self):
        return self.world.llm

    @property
    def registry(self):
        return self.world.registry

    @property
    def permissions(self):
        return self.world.permissions

    @property
    def evolution(self) -> EvolutionEngine | None:
        return self.evolution_engine
