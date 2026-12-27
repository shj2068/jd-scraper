"""编排器：任务路由（确定性）、预算控制、冲突裁决、注册与版本；是代码不是模型。

- 订阅事件总线 events 主题，五类事件固定 DAG 路由（禁止回边、链路长 ≤6 跳）；
- 幂等可重放：同一幂等键只处理一次；无法路由的事件挂起告警，绝不猜测；
- 回滚优先于任何在线优化任务：每个事件开始时先完成挂起的回滚；
- 预算控制：每阶段预算账本，超限即中止并标注降级（规则结果/人工）；
- 故障降级：子智能体停用/不可用时，链路按预定降级路径继续并标注，绝不静默；
- 所有子体产出的契约消息经契约注册表校验后发布到消息总线。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..agents.base import AgentResult
from ..agents.sa02_judgement import FEATURE_KEYS
from ..contracts import CURRENT_VERSIONS, ContractRegistry, make_message
from ..core.budget import Budget
from ..core.errors import (
    ApprovalError, BudgetExceeded, ContractViolationError, NoProcessCardError,
)
from ..core.ids import (
    make_trace_key, new_evidence_id, new_id, new_task_id,
)
from ..models.physics import heat_input_pair
from .events import Event
from .router import ROUTES, Route

STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_DEGRADED = "DEGRADED"
STATUS_ABORTED = "ABORTED"
STATUS_FAILED = "FAILED"
STATUS_PENDING_HUMAN = "PENDING_HUMAN"


@dataclass
class TaskRecord:
    task_id: str
    event_type: str
    task_type: str
    trace_key: str
    seam_id: str | None
    priority: int
    event_id: str
    status: str = STATUS_PENDING
    path: list[str] = field(default_factory=list)
    hops: int = 0
    outcomes: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    messages: list[Any] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    budget_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    audit_ids: list[int] = field(default_factory=list)
    degraded: bool = False
    annotations: list[str] = field(default_factory=list)
    payload_overrides: dict[str, Any] = field(default_factory=dict)
    started_at_ms: float = 0.0
    finished_at_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "event_type": self.event_type,
            "task_type": self.task_type,
            "trace_key": self.trace_key,
            "seam_id": self.seam_id,
            "priority": self.priority,
            "event_id": self.event_id,
            "status": self.status,
            "path": list(self.path),
            "hops": self.hops,
            "outcomes": list(self.outcomes),
            "result": self.result,
            "messages": [
                m.to_dict() if hasattr(m, "to_dict") else m for m in self.messages
            ],
            "notes": list(self.notes),
            "budget_snapshots": self.budget_snapshots,
            "audit_ids": list(self.audit_ids),
            "degraded": self.degraded,
            "annotations": list(self.annotations),
            "started_at_ms": self.started_at_ms,
            "finished_at_ms": self.finished_at_ms,
        }


class Orchestrator:
    def __init__(self, clock, world, agents: dict[str, Any], bus, *,
                 registry: ContractRegistry | None = None):
        self.clock = clock
        self.world = world
        self.agents = dict(agents)
        self.bus = bus
        self.registry = registry or ContractRegistry()
        self.tasks: dict[str, TaskRecord] = {}
        self.task_order: list[str] = []
        self._event_to_task: dict[str, str] = {}
        self._processed: set[str] = set()
        self._task_budgets: dict[str, dict[str, Budget]] = {}
        self._attribution_by_seam: dict[str, dict[str, Any]] = {}
        self._pending_human: dict[str, dict[str, Any]] = {}
        self.global_budget_overrides: dict[str, dict[str, Any]] = {}
        self.disabled_agents: set[str] = set()
        self.unroutable: list[dict[str, Any]] = []
        self.rollbacks_completed: list[str] = []
        self.auto_confirm = True
        self.on_task_complete: Any = None
        self.seam_counter = 0
        self._handlers = {
            "weld.result": self._exec_single_seam,
            "judgement.ng": self._exec_anomaly_closure,
            "drift.alert": self._exec_model_review,
            "calibration.done": self._exec_calibration_review,
            "knowledge.query": self._exec_knowledge_qa,
        }

    # ------------------------------------------------------------------ 对外接口
    def disable_agent(self, agent_id: str) -> None:
        self.disabled_agents.add(agent_id)

    def enable_agent(self, agent_id: str) -> None:
        self.disabled_agents.discard(agent_id)

    def set_budget_override(self, spec_name: str, overrides: dict[str, Any] | None) -> None:
        if overrides:
            self.global_budget_overrides[spec_name] = dict(overrides)
        else:
            self.global_budget_overrides.pop(spec_name, None)

    def submit(self, event_type: str, payload: dict[str, Any] | None = None, *,
               event_id: str | None = None, idempotency_key: str | None = None,
               source: str = "api") -> TaskRecord | None:
        """发布事件并驱动总线投递；总线离线时事件留在本地缓冲并返回 None。"""
        ev = Event(
            event_type=event_type, payload=dict(payload or {}),
            event_id=event_id or new_id("EVT"), idempotency_key=idempotency_key,
            created_at_ms=self.clock.now_ms(), source=source,
        )
        self.bus.publish("events", ev)
        if self.bus.offline:
            return None
        self.bus.drain()
        tid = self._event_to_task.get(ev.event_id)
        return self.tasks.get(tid) if tid else None

    def submit_batch(self, specs: list[tuple[str, dict[str, Any]]], *,
                     source: str = "api") -> list[TaskRecord]:
        """批量提交：按事件优先级稳定排序后统一投递（回滚优先/实时优先规则）。"""
        events: list[Event] = []
        for event_type, payload in specs:
            payload = dict(payload or {})
            events.append(Event(
                event_type=event_type, payload=payload,
                event_id=payload.get("event_id") or new_id("EVT"),
                idempotency_key=payload.get("idempotency_key"),
                created_at_ms=self.clock.now_ms(), source=source,
            ))
        events.sort(key=lambda e: ROUTES[e.event_type].priority if e.event_type in ROUTES else 99)
        for ev in events:
            self.bus.publish("events", ev)
        if not self.bus.offline:
            self.bus.drain()
        out: list[TaskRecord] = []
        for ev in events:
            tid = self._event_to_task.get(ev.event_id)
            if tid and tid in self.tasks:
                out.append(self.tasks[tid])
        return out

    def task_for_event(self, event_id: str) -> TaskRecord | None:
        tid = self._event_to_task.get(event_id)
        return self.tasks.get(tid) if tid else None

    def tasks_of(self, event_type: str) -> list[TaskRecord]:
        return [self.tasks[t] for t in self.task_order if self.tasks[t].event_type == event_type]

    def status_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for t in self.tasks.values():
            out[t.status] = out.get(t.status, 0) + 1
        return out

    def confirm_pending(self, task_id: str, *, approver: str = "",
                        note: str = "") -> TaskRecord:
        """人工确认关口：由当班确认人签认后，继续执行 SA-05 抽检加严排程。

        严守受控入口：只有 PENDING_HUMAN 任务且带签认人时才能恢复；写入审计链；
        不重复触发进化反馈回调（PENDING_HUMAN 完成时已采集过任务反馈）。
        """
        approver = str(approver or "").strip()
        if not approver:
            raise ApprovalError("人工确认必须由签认人确认（approver 不能为空）")
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(f"未知任务: {task_id}")
        if task.status != STATUS_PENDING_HUMAN:
            raise ValueError(f"任务不在待人工确认状态: {task.status}")
        ctx = self._pending_human.get(task_id)
        if ctx is None:
            raise ValueError("待确认任务缺少上下文，不能自动恢复")
        seam_id = ctx.get("seam_id") or task.seam_id
        attribution = dict(ctx.get("attribution") or {})
        eight = dict(ctx.get("eight") or {})
        daily_tests = int(ctx.get("daily_tests", 50) or 50)
        level = self.world.level
        self._audit(task, "HUMAN", "human.confirm_8d", {
            "task_id": task_id, "seam_id": seam_id,
            "approver": approver, "note": note,
        })
        task.annotations.append(f"人工确认：{approver}（{note or '同意继续'}）")
        sa05 = self._invoke_stage(
            task, "SA-05",
            {"kind": "sampling_adjust", "seam_id": seam_id,
             "attribution": attribution, "daily_tests": daily_tests},
            budget=self._budget(task, "批次探索排程"), level=level,
        )
        sampling_plan = None
        if sa05 is not None and sa05.status == "ok":
            sampling_plan = sa05.outputs.get("sampling_plan")
        else:
            self._degrade(task, "SA-05 不可用：抽检加严计划未生成，转人工排程")
        previous = dict(task.result or {})
        task.result = {
            **previous,
            "outcome": "8D初稿＋抽检加严任务",
            "seam_id": seam_id,
            "attribution_category": attribution.get(
                "category", previous.get("attribution_category"),
            ),
            "eight_d_markdown": eight.get(
                "eight_d_markdown", previous.get("eight_d_markdown"),
            ),
            "knowledge_mode_code": eight.get("knowledge_mode_code"),
            "knowledge_written": eight.get("knowledge_written"),
            "sampling_plan": sampling_plan,
        }
        task.status = STATUS_DEGRADED if task.degraded else STATUS_SUCCEEDED
        task.finished_at_ms = self.clock.now_ms()
        self._pending_human.pop(task_id, None)
        self._audit(
            task, "SA-ORCH",
            "orchestrator.task.degraded" if task.degraded else "orchestrator.task.completed",
            {
                "task_id": task_id, "status": task.status, "path": list(task.path),
                "outcome": task.result.get("outcome"), "human_confirmed_by": approver,
            },
        )
        return task

    # ------------------------------------------------------------------ 事件入口
    def on_event(self, event: Any) -> None:
        if not isinstance(event, Event):
            if isinstance(event, dict) and "event_type" in event:
                event = Event(
                    event_type=event["event_type"],
                    payload=dict(event.get("payload") or {}),
                    event_id=str(event.get("event_id") or ""),
                    idempotency_key=event.get("idempotency_key"),
                    created_at_ms=float(event.get("created_at_ms") or 0.0),
                    source=str(event.get("source", "bus")),
                )
            else:
                return
        key = event.idempotency_key or event.event_id
        if key in self._processed:
            self.world.audit.append(
                "SA-ORCH", "orchestrator.event.duplicate", executed_at_ms=self.clock.now_ms(),
                detail={"event_id": event.event_id, "event_type": event.event_type},
            )
            return
        route: Route | None = ROUTES.get(event.event_type)
        if route is None:
            self.unroutable.append({
                "event_id": event.event_id, "event_type": event.event_type,
                "payload": event.payload, "at_ms": self.clock.now_ms(),
            })
            self.world.audit.append(
                "SA-ORCH", "orchestrator.unroutable", executed_at_ms=self.clock.now_ms(),
                detail={"event_type": event.event_type, "event_id": event.event_id,
                        "action": "hold_and_alarm"},
            )
            self._processed.add(key)
            return
        self._processed.add(key)
        # 回滚优先于任何在线优化任务
        self._complete_rollbacks()

        payload = dict(event.payload or {})
        obs = payload.get("observation")
        seam_hint = payload.get("seam_id") or (obs.get("seam_id") if isinstance(obs, dict) else None)
        task_id = new_task_id()
        task = TaskRecord(
            task_id=task_id, event_type=event.event_type, task_type=route.task_type,
            trace_key=make_trace_key(seam_hint, task_id), seam_id=seam_hint,
            priority=route.priority, event_id=event.event_id, status=STATUS_RUNNING,
            payload_overrides=dict(payload.get("budget_overrides") or {}),
            started_at_ms=self.clock.now_ms(),
        )
        self.tasks[task_id] = task
        self.task_order.append(task_id)
        self._event_to_task[event.event_id] = task_id
        self._audit(task, "SA-ORCH", "orchestrator.task.started", {
            "task_id": task_id, "event_type": event.event_type,
            "task_type": route.task_type, "priority": route.priority,
        })
        try:
            self._handlers[event.event_type](task, event)
        except BudgetExceeded as exc:
            task.status = STATUS_ABORTED
            task.degraded = True
            annotation = (
                f"预算超限中止（{exc.spec_name}:{exc.reason}，used={exc.used}, limit={exc.limit}）"
                " → 回落规则结果并标注降级"
            )
            task.annotations.append(annotation)
            task.result = {
                **(task.result or {}),
                "outcome": "budget_aborted", "degraded": True,
                "annotation": annotation, "fallback": "规则结果/人工处理",
            }
            self._audit(task, "SA-ORCH", "budget.exceeded", {
                "spec": exc.spec_name, "reason": exc.reason,
                "used": exc.used, "limit": exc.limit, "task_id": task_id,
            })
        except Exception as exc:  # noqa: BLE001 - 任务失败必须记账，不得静默
            task.status = STATUS_FAILED
            task.result = {
                **(task.result or {}),
                "outcome": "failed", "error": f"{type(exc).__name__}: {exc}",
            }
            self._audit(task, "SA-ORCH", "orchestrator.task.failed", {
                "task_id": task_id, "error": f"{type(exc).__name__}: {exc}",
            })
        finally:
            if task.status == STATUS_RUNNING:
                task.status = STATUS_DEGRADED if task.degraded else STATUS_SUCCEEDED
            task.finished_at_ms = self.clock.now_ms()
            self._audit(
                task, "SA-ORCH",
                "orchestrator.task.degraded" if task.degraded else "orchestrator.task.completed",
                {
                    "task_id": task_id, "status": task.status, "path": list(task.path),
                    "outcome": (task.result or {}).get("outcome"),
                },
            )
            # 可选回调：被动反馈采集（进化未启用时不挂载，行为与原版完全一致）
            if self.on_task_complete is not None:
                try:
                    self.on_task_complete(task)
                except Exception as exc:  # noqa: BLE001 - 反馈采集失败不得影响任务结果
                    self.world.audit.append(
                        "SA-ORCH", "evolution.observe_failed",
                        trace_key=task.trace_key, executed_at_ms=self.clock.now_ms(),
                        detail={
                            "task_id": task_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )

    # ------------------------------------------------------------------ 基础能力
    def _audit(self, task: TaskRecord | None, actor: str, action: str,
               detail: dict[str, Any] | None = None) -> Any:
        rec = self.world.audit.append(
            actor, action, trace_key=task.trace_key if task else "",
            executed_at_ms=self.clock.now_ms(), detail=dict(detail or {}),
        )
        if task is not None:
            task.audit_ids.append(rec.seq)
        return rec

    def _degrade(self, task: TaskRecord, annotation: str) -> None:
        task.degraded = True
        task.annotations.append(annotation)
        self._audit(task, "SA-ORCH", "orchestrator.task.degraded", {"annotation": annotation})

    def _budget(self, task: TaskRecord, spec_name: str) -> Budget:
        cache = self._task_budgets.setdefault(task.task_id, {})
        if spec_name in cache:
            return cache[spec_name]
        ov: dict[str, Any] = dict(self.global_budget_overrides.get(spec_name) or {})
        ev_ov = task.payload_overrides.get(spec_name)
        if isinstance(ev_ov, dict):
            ov.update(ev_ov)
        budget = Budget(spec_name, overrides=ov or None)
        cache[spec_name] = budget
        return budget

    def _complete_rollbacks(self) -> str | None:
        try:
            target = self.world.models.complete_pending_rollback(writer="SA-08")
        except Exception:  # noqa: BLE001 - 回滚失败不阻塞主链路，转人工
            target = None
        if target is not None:
            self.rollbacks_completed.append(target)
            self.world.audit.append(
                "SA-ORCH", "model.rollback.completed", executed_at_ms=self.clock.now_ms(),
                detail={"target_version": target, "priority": "rollback_first"},
            )
        return target

    def _invoke_stage(self, task: TaskRecord, agent_id: str, task_input: dict[str, Any], *,
                      budget: Budget, level: str | None = None) -> AgentResult | None:
        agent = self.agents.get(agent_id)
        if agent is None or agent_id in self.disabled_agents:
            task.notes.append(f"{agent_id} 不可用（已禁用或未注册）")
            return None
        guardian = getattr(self.world, "guardian", None)
        if guardian is not None:
            guardian.beat(agent_id)
        self.clock.advance(agent.nominal_latency_ms)
        budget.charge_latency(agent.nominal_latency_ms, note=agent_id)
        if agent.gpu_pct > 0:
            budget.observe_compute(agent.gpu_pct, note=agent_id)
        task.path.append(agent_id)
        task.hops = len(task.path)
        ctx = {
            "trace_key": task.trace_key,
            "task_id": task.task_id,
            "budget": budget,
            "level": level or self.world.level,
        }
        res = agent.handle(task_input, ctx)
        if res is None:
            res = AgentResult(status="error", annotation=f"{agent_id} 返回空结果")
        task.outcomes.append({
            "agent": agent_id, "status": res.status, "notes": list(res.notes),
            "annotation": res.annotation, "degraded": res.degraded,
        })
        if res.annotation:
            task.annotations.append(res.annotation)
        if res.degraded:
            task.degraded = True
        task.notes.extend(res.notes)
        task.budget_snapshots[budget.spec.name] = budget.snapshot()
        for msg in res.messages:
            self._publish_message(task, msg)
        return res

    def _publish_message(self, task: TaskRecord, msg: Any) -> bool:
        try:
            self.registry.validate(msg)
        except ContractViolationError as exc:
            task.notes.append(f"契约校验失败 {msg.contract}/{msg.version}: {exc}")
            self._degrade(task, f"契约校验失败 {msg.contract}/{msg.version}: {exc}")
            return False
        task.messages.append(msg)
        self.bus.publish("messages", msg)
        return True

    def _make_and_publish(self, task: TaskRecord, contract: str, version: str,
                          payload: dict[str, Any], *, producer: str, idempotency_key: str,
                          seam_id: str | None = None, evidence_id: str | None = None) -> Any:
        msg = make_message(
            contract, version, payload, producer=producer, trace_key=task.trace_key,
            seam_id=seam_id, task_id=task.task_id, created_at_ms=self.clock.now_ms(),
            idempotency_key=idempotency_key, evidence_id=evidence_id or new_evidence_id(),
        )
        self._publish_message(task, msg)
        return msg

    def _enqueue_ng(self, task: TaskRecord, seam_id: str, weld: dict[str, Any],
                    context: dict[str, Any], features: dict[str, Any],
                    attribution: dict[str, Any]) -> Event:
        evt = Event(
            event_type="judgement.ng",
            payload={
                "seam_id": seam_id, "weld_result": weld, "context": context,
                "features": features, "attribution": attribution,
            },
            created_at_ms=self.clock.now_ms(), source="orchestrator",
        )
        self.bus.publish("events", evt)
        return evt

    # ------------------------------------------------------------------ ① 单缝判定与自适应
    def _exec_single_seam(self, task: TaskRecord, event: Event) -> None:
        payload = event.payload
        obs = dict(payload.get("observation") or {})
        seam_id = obs.get("seam_id")
        if not seam_id:
            task.status = STATUS_FAILED
            task.result = {"outcome": "invalid_event", "error": "缺少 observation.seam_id"}
            return
        self.seam_counter += 1
        seam_index = int(payload.get("seam_index", self.seam_counter))
        level = self.world.level
        budget_judge = self._budget(task, "单缝判定")

        sa01 = self._invoke_stage(task, "SA-01", {"observation": obs}, budget=budget_judge, level=level)
        if sa01 is None or sa01.status != "ok":
            self.world.guardian.on_missed_seam()
            self._degrade(task, "SA-01 不可用：本缝数据未入档，按检测失联计数")
            task.result = {"outcome": "perception_unavailable", "seam_id": seam_id, "degraded": True}
            return
        out1 = sa01.outputs
        features = out1["features"]
        quality = out1["quality"]
        context = out1["context"]
        reject = bool(out1.get("reject"))

        if level == "L0":
            task.result = {
                "outcome": "L0_observe_only", "seam_id": seam_id, "verdict": "OBSERVE",
                "features": features, "quality": quality,
            }
            task.notes.append("L0 观测：只记录只提示，不判定不调参")
            return

        sa02 = self._invoke_stage(
            task, "SA-02",
            {"seam_id": seam_id, "features": features, "quality": quality,
             "context": context, "reject": reject},
            budget=budget_judge, level=level,
        )
        if sa02 is None or sa02.status != "ok":
            weld = self._threshold_mode_judgement(task, seam_id, out1, context)
            self._degrade(task, "SA-02 不可用：回落经验阈值判定（阈值模式），只检测不优化、禁止写参数")
            task.result = {
                "outcome": "threshold_mode", "seam_id": seam_id,
                "verdict": weld.get("verdict"), "weld_result": weld, "degraded": True,
            }
            return

        weld = sa02.outputs["weld_result"]
        verdict = weld.get("verdict")

        # SA-07 安全观测：红线二偏差 / G7 置信度趋势（冻结后续全部写入）
        freezes = self.world.guardian.observe_result(weld)
        if freezes:
            task.annotations.extend(freezes)
            task.notes.append("SA-07 观测到红线/看门狗事件：" + "; ".join(freezes))

        # 下一缝验证上一缝调参：verify.done
        sa04_agent = self.agents.get("SA-04")
        if sa04_agent is not None and "SA-04" not in self.disabled_agents:
            for vmsg in sa04_agent.on_next_result(weld, trace_key=task.trace_key, task_id=task.task_id):
                self._publish_message(task, vmsg)

        if verdict == "REJECT":
            task.notes.append("拒判转人工：信号丢失/置信不足，不调参")
            task.result = {
                "outcome": "拒判转人工", "seam_id": seam_id, "verdict": verdict,
                "weld_result": weld, "reason": weld.get("reason"),
            }
            return

        sa04_input: dict[str, Any] = {
            "seam_id": seam_id, "weld_result": weld, "context": context,
            "attribution": None, "params": context.get("params"),
            "auth_token": payload.get("auth_token"), "seam_index": seam_index,
        }
        budget_tune = self._budget(task, "缝间自适应")

        if verdict == "OK":
            sa04_ok = self._invoke_stage(task, "SA-04", sa04_input, budget=budget_tune, level=level)
            if sa04_ok is None or sa04_ok.status != "ok":
                self._degrade(task, "SA-04 不可用：仅完成判定，本缝不做自适应")
                task.result = {
                    "outcome": "不建议调整", "seam_id": seam_id, "verdict": verdict,
                    "weld_result": weld, "sa04_unavailable": True,
                }
                return
            task.result = {
                "outcome": "不建议调整", "seam_id": seam_id, "verdict": verdict,
                "weld_result": weld, "reason": sa04_ok.outputs.get("reason", "in_window_ok"),
                "sa04_outcome": sa04_ok.outputs.get("outcome"),
            }
            return

        # NG / SUSPECT → 归因诊断（SA-03）
        sa03 = self._invoke_stage(
            task, "SA-03",
            {"seam_id": seam_id, "weld_result": weld, "context": context, "features": features},
            budget=self._budget(task, "归因诊断"), level=level,
        )
        if sa03 is None or sa03.status != "ok":
            self._degrade(task, "SA-03 不可用：归因降级，禁止自动调参，转人工复核（只检测不优化）")
            task.result = {
                "outcome": "attribution_unavailable_no_tuning", "seam_id": seam_id,
                "verdict": verdict, "weld_result": weld, "degraded": True,
            }
            return
        attribution = sa03.outputs["attribution"]
        self._attribution_by_seam[seam_id] = attribution
        sa04_input["attribution"] = attribution

        sa04 = self._invoke_stage(task, "SA-04", sa04_input, budget=budget_tune, level=level)
        if sa04 is None or sa04.status != "ok":
            if sa04 is not None and sa04.status == "denied":
                self._degrade(task, "SA-04 权限不足（当前等级不可调参）：归因已出，转人工")
            else:
                self._degrade(task, "SA-04 不可用：只检测不优化，转人工处理")
            task.result = {
                "outcome": "tuning_unavailable", "seam_id": seam_id, "verdict": verdict,
                "weld_result": weld, "attribution": attribution, "degraded": True,
            }
            if verdict == "NG":
                self._enqueue_ng(task, seam_id, weld, context, features, attribution)
            return

        out4 = sa04.outputs
        if out4.get("gate_invoked"):
            task.path.append("SA-07")
            task.hops = len(task.path)
        sa04_outcome = out4.get("outcome")
        reason = out4.get("reason", "")
        outcome = {
            "applied": "param.applied",
            "suggested": "param.suggest",
            "queued": "排队待人工确认",
        }.get(sa04_outcome, "不建议调整")
        result: dict[str, Any] = {
            "outcome": outcome, "seam_id": seam_id, "verdict": verdict,
            "weld_result": weld, "attribution": attribution,
            "sa04_outcome": sa04_outcome, "reason": reason,
            "change_seq": out4.get("change_seq"), "applied": out4.get("applied"),
            "suggest": out4.get("suggest"), "gate_invoked": bool(out4.get("gate_invoked")),
        }
        if out4.get("rolled_back") is not None:
            result["rolled_back"] = out4.get("rolled_back")
        if verdict == "NG":
            ng_evt = self._enqueue_ng(task, seam_id, weld, context, features, attribution)
            result["closure_event_id"] = ng_evt.event_id
        task.result = result

    def _threshold_mode_judgement(self, task: TaskRecord, seam_id: str,
                                  out1: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        """SA-02 不可用时的经验阈值降级判定：只检测不优化、禁止写参数。"""
        features = out1["features"]
        quality = out1["quality"]
        reject = bool(out1.get("reject"))
        params = dict(context.get("params") or {})
        try:
            card = self.world.cards.get_active(
                context.get("material"), context.get("thickness_mm"), context.get("joint_type"),
            )
            window = [float(x) for x in card["penetration_window_mm"]]
        except NoProcessCardError:
            window = [0.0, float("inf")]
        keyhole_mean = features.get("keyhole_mean_mm")
        if reject or keyhole_mean is None:
            verdict, pen, conf = "REJECT", 0.0, 0.0
            reason = "threshold_mode:perception_rejected"
        else:
            pen = round(float(keyhole_mean), 6)
            conf = 0.5
            if window[0] <= pen <= window[1]:
                verdict, reason = "OK", "threshold_mode:in_window"
            else:
                verdict, reason = "NG", "threshold_mode:out_of_window"
        try:
            phys = heat_input_pair(params, float(context.get("thickness_mm") or 1.0))
        except Exception:  # noqa: BLE001
            phys = {"E": None, "J": None}
        payload = {
            "seam_id": seam_id, "penetration_mm": pen, "verdict": verdict,
            "confidence": conf, "ci_low_mm": pen, "ci_high_mm": pen,
            "model_version": "THRESHOLD-MODE", "rejected": verdict == "REJECT",
            "bias_mm": 0.0, "sensor_health": float(quality.get("sensor_health", 0.0) or 0.0),
            "threshold_version": "TH-RULE-1.0", "reason": reason, "untrusted": False,
            "physics": {"E": phys.get("E"), "J": phys.get("J"), "heat_ok": False},
            "features": {k: features.get(k) for k in FEATURE_KEYS},
            "disposition": "阈值模式（降级判定，转人工复核）",
        }
        self._make_and_publish(
            task, "weld.result", CURRENT_VERSIONS["weld.result"], payload,
            producer="ORCHESTRATOR(threshold)",
            idempotency_key=f"weld.result:{seam_id}", seam_id=seam_id,
        )
        return payload

    # ------------------------------------------------------------------ ② NG → 异常闭环
    def _exec_anomaly_closure(self, task: TaskRecord, event: Event) -> None:
        payload = event.payload
        level = self.world.level
        seam_id = payload.get("seam_id")
        weld = dict(payload.get("weld_result") or {})
        context = dict(payload.get("context") or {})
        features = dict(payload.get("features") or {})
        attribution = payload.get("attribution")

        if attribution is None:
            sa03 = self._invoke_stage(
                task, "SA-03",
                {"seam_id": seam_id, "weld_result": weld, "context": context, "features": features},
                budget=self._budget(task, "归因诊断"), level=level,
            )
            if sa03 is None or sa03.status != "ok":
                self._degrade(task, "SA-03 不可用：异常闭环降级为人工处理")
                task.result = {"outcome": "异常闭环降级（人工）", "seam_id": seam_id, "degraded": True}
                return
            attribution = sa03.outputs["attribution"]
            self._attribution_by_seam[seam_id] = attribution
        else:
            sa03 = self._invoke_stage(
                task, "SA-03",
                {"seam_id": seam_id, "weld_result": weld, "context": context,
                 "features": features, "prior_attribution": attribution},
                budget=self._budget(task, "归因诊断"), level=level,
            )
            if sa03 is None or sa03.status != "ok":
                self._degrade(task, "SA-03 不可用：异常闭环复用单缝链路已产出的归因结论")
            else:
                attribution = sa03.outputs.get("attribution", attribution)

        # SA-06 8D 成文（以 SA-03 结论为准，不得改判）
        sa06 = self._invoke_stage(
            task, "SA-06",
            {"kind": "finalize_8d", "attribution": attribution, "seam_id": seam_id,
             "context": context, "disposition": str(weld.get("disposition", "自动判定"))},
            budget=self._budget(task, "8D成文"), level=level,
        )
        eight: dict[str, Any] = {}
        if sa06 is not None and sa06.status == "ok":
            eight = sa06.outputs
        else:
            self._degrade(task, "SA-06 不可用：8D 未成文，转人工编写")

        # 人工确认关口
        if not self.auto_confirm:
            task.status = STATUS_PENDING_HUMAN
            task.annotations.append("8D 初稿已出，待人工确认后调整抽检计划")
            task.result = {
                "outcome": "8D初稿＋待人工确认", "seam_id": seam_id,
                "attribution_category": attribution.get("category"),
                "eight_d_markdown": eight.get("eight_d_markdown"),
            }
            self._pending_human[task.task_id] = {
                "seam_id": seam_id,
                "attribution": dict(attribution),
                "eight": dict(eight),
                "daily_tests": int(payload.get("daily_tests", 50) or 50),
            }
            return

        # SA-05 调整抽检计划（加严）
        sa05 = self._invoke_stage(
            task, "SA-05",
            {"kind": "sampling_adjust", "seam_id": seam_id, "attribution": attribution,
             "daily_tests": int(payload.get("daily_tests", 50) or 50)},
            budget=self._budget(task, "批次探索排程"), level=level,
        )
        sampling_plan = None
        if sa05 is not None and sa05.status == "ok":
            sampling_plan = sa05.outputs.get("sampling_plan")
        else:
            self._degrade(task, "SA-05 不可用：抽检加严计划未生成，转人工排程")
        task.result = {
            "outcome": "8D初稿＋抽检加严任务", "seam_id": seam_id,
            "attribution_category": attribution.get("category"),
            "eight_d_markdown": eight.get("eight_d_markdown"),
            "knowledge_mode_code": eight.get("knowledge_mode_code"),
            "knowledge_written": eight.get("knowledge_written"),
            "sampling_plan": sampling_plan,
        }

    # ------------------------------------------------------------------ ③ 漂移告警 → 模型复核
    def _exec_model_review(self, task: TaskRecord, event: Event) -> None:
        payload = event.payload
        level = self.world.level
        alert = payload.get("alert")
        if alert is None and "metric" in payload:
            alert = {
                k: payload.get(k) for k in
                ("alert_id", "metric", "value", "threshold", "window", "severity", "model_version")
                if k in payload
            }
            if not alert.get("alert_id"):
                alert["alert_id"] = new_id("DRIFT")
        if alert is None and payload.get("metrics") is not None:
            sa08_agent = self.agents.get("SA-08")
            if sa08_agent is not None:
                drift_msg = sa08_agent.evaluate_drift(
                    payload["metrics"], trace_key=task.trace_key, task_id=task.task_id,
                )
                alert = dict(drift_msg.payload)
        if not alert:
            task.status = STATUS_FAILED
            task.result = {"outcome": "invalid_event", "error": "缺少漂移告警内容"}
            return

        # 1) SA-08 复核（严重退化请求回滚 → 立即完成，回滚优先于在线优化）
        sa08 = self._invoke_stage(
            task, "SA-08", {"kind": "drift_analyze", "alert": alert},
            budget=self._budget(task, "归因诊断"), level=level,
        )
        analysis = sa08.outputs.get("analysis") if (sa08 is not None and sa08.status == "ok") else None
        rolled_back_to = None
        if analysis is None:
            self._degrade(task, "SA-08 不可用：漂移复核降级，回滚决策暂缓，转人工")
        elif analysis.get("rollback_requested"):
            rolled_back_to = self._complete_rollbacks()
            if rolled_back_to:
                task.notes.append(f"回滚优先：已回滚至 {rolled_back_to}（优先于在线优化任务）")

        # 2) SA-03 漂移归因
        sa03 = self._invoke_stage(
            task, "SA-03", {"kind": "drift", "alert": alert},
            budget=self._budget(task, "归因诊断"), level=level,
        )
        attr = None
        recommendation = None
        if sa03 is not None and sa03.status == "ok":
            attr = sa03.outputs["attribution"]
            recommendation = sa03.outputs.get("recommendation")
        else:
            self._degrade(task, "SA-03 不可用：漂移归因降级为人工复核")

        # 3) SA-06 成文并沉淀
        eight_d = None
        if attr is not None:
            target_seam = str(alert.get("alert_id") or new_id("DRIFT"))
            sa06 = self._invoke_stage(
                task, "SA-06",
                {"kind": "finalize_8d", "attribution": attr, "seam_id": target_seam,
                 "context": {}, "disposition": f"模型复核：{recommendation or '人工复核'}"},
                budget=self._budget(task, "8D成文"), level=level,
            )
            if sa06 is not None and sa06.status == "ok":
                eight_d = sa06.outputs.get("eight_d_markdown")
            else:
                self._degrade(task, "SA-06 不可用：模型复核报告未成文，转人工编写")

        task.result = {
            "outcome": recommendation or "人工复核",
            "alert": alert, "analysis": analysis, "rolled_back_to": rolled_back_to,
            "recommendation": recommendation, "attribution": attr,
            "eight_d_markdown": eight_d,
        }

    # ------------------------------------------------------------------ ④ 标定完成回标 → 样本入库与复评
    def _exec_calibration_review(self, task: TaskRecord, event: Event) -> None:
        payload = event.payload
        level = self.world.level
        cal = dict(payload.get("calibration") or {})
        bundle = payload.get("bundle") or payload.get("candidate_bundle")
        if not isinstance(bundle, dict) or not bundle.get("version"):
            task.status = STATUS_FAILED
            task.result = {"outcome": "invalid_event", "error": "缺少 candidate_bundle.version"}
            return
        candidate_version = str(bundle["version"])

        # 1) SA-05 发布候选版本（离线/影子；模型仓库唯一写者；初始 shadow 不激活）
        sa05 = self._invoke_stage(
            task, "SA-05", {"kind": "publish_model", "bundle": bundle},
            budget=self._budget(task, "批次探索排程"), level=level,
        )
        if sa05 is None or sa05.status != "ok":
            self._degrade(task, "SA-05 不可用或发布失败：候选版本未入库，维持现役")
            task.result = {
                "outcome": "维持现役", "candidate_version": candidate_version,
                "reason": "publish_unavailable", "degraded": True,
            }
            return
        published = str(sa05.outputs.get("published", candidate_version))

        # calibration.done 回标契约消息
        cal_payload = {
            "calibration_id": cal.get("calibration_id") or new_id("CAL"),
            "material": cal.get("material", ""),
            "thickness_mm": float(cal.get("thickness_mm", 0.0) or 0.0),
            "joint_type": cal.get("joint_type", ""),
            "sample_count": int(cal.get("sample_count", 0) or 0),
            "model_version": published,
            "metrics": dict(cal.get("metrics") or {}),
        }
        self._make_and_publish(
            task, "calibration.done", CURRENT_VERSIONS["calibration.done"], cal_payload,
            producer="SA-05", idempotency_key=f"calibration.done:{cal_payload['calibration_id']}",
        )

        # 2) SA-08 版本决定（离线 L4 能力）
        metrics = {**cal_payload["metrics"], "sample_count": cal_payload["sample_count"]}
        sa08 = self._invoke_stage(
            task, "SA-08",
            {"kind": "version_decision", "candidate_version": published, "metrics": metrics},
            budget=self._budget(task, "批次探索排程"), level=level,
        )
        if sa08 is not None and sa08.status == "ok":
            decision = sa08.outputs["version_decision"]
        else:
            decision = {
                "decision": "维持现役", "candidate_version": published,
                "metrics_ok": False, "reason": "SA-08 版本决定不可用",
            }
            self._degrade(task, "SA-08 不可用：版本决定降级为维持现役")

        # 3) SA-02 影子复评（候选版本在历史样本上复算，不写产线）
        samples = payload.get("evaluation_samples") or []
        try:
            candidate_bundle = self.world.models.get(published)
        except KeyError:
            candidate_bundle = bundle
        sa02 = self._invoke_stage(
            task, "SA-02",
            {"kind": "shadow_eval", "candidate_version": published,
             "bundle": candidate_bundle, "samples": samples},
            budget=self._budget(task, "单缝判定"), level=level,
        )
        shadow = None
        if sa02 is not None and sa02.status == "ok":
            shadow = sa02.outputs.get("shadow")
        elif samples:
            self._degrade(task, "SA-02 不可用：影子复评缺失，仅保留版本决定")

        task.result = {
            "outcome": decision.get("decision", "维持现役"),
            "candidate_version": published,
            "version_decision": decision,
            "shadow": shadow,
            "calibration": cal_payload,
        }

    # ------------------------------------------------------------------ ⑤ 人工问询 → 知识问答
    def _exec_knowledge_qa(self, task: TaskRecord, event: Event) -> None:
        payload = event.payload
        query = str(payload.get("query", ""))
        requester = payload.get("requester", "operator")
        sa06 = self._invoke_stage(
            task, "SA-06", {"kind": "qa", "query": query, "requester": requester},
            budget=self._budget(task, "知识问答"), level=self.world.level,
        )
        if sa06 is None or sa06.status != "ok":
            self._degrade(task, "SA-06 不可用：知识问答降级")
            task.result = {
                "outcome": "不确定（问答不可用）",
                "answer": "不确定：问答服务暂不可用。", "certain": False,
                "citations": [], "query": query, "requester": requester,
            }
            return
        out = sa06.outputs
        task.result = {
            "outcome": "带出处回答" if out.get("certain") else "不确定",
            "answer": out["answer"]["answer"], "certain": bool(out.get("certain")),
            "citations": out.get("citations", []), "query": query, "requester": requester,
        }
