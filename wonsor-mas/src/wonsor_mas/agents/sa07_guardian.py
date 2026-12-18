"""SA-07 守门与合规（治理权，事件级）。

- 执行 G1–G3 / G5–G7 门控，校验 SA-04 提供的 G4 仿真预演证据（依赖 SA-04 侧调用仿真工具）；
- 双签校验（G6）：L2 工程师预授权 + 当班确认；L3 工艺与生产双签；缺失/无效转人工队列不执行；
- 看门狗 G7：检测失联 >3 缝 / 置信度连续下降 → 冻结全部写入并报警；
- 红线二 |b|≤0.1mm、红线三累计 ±8% 人工复位；
- 否决权不可被上层覆盖：编排器/SA-04 只能遵循 decision.allowed。
"""
from __future__ import annotations

from typing import Any

from ..contracts import CURRENT_VERSIONS
from ..core.errors import ApprovalError
from ..governance.auth import validate_token
from ..governance.gates import (
    GateContext,
    GateDecision,
    GateOutcome,
    WatchdogState,
    check_bias_freeze,
    evaluate_gates,
)
from ..governance.redlines import (
    CUMULATIVE_OFFSET_LIMIT_PCT,
    PCT_DIMS,
    cumulative_offsets,
)
from .base import AgentResult, SubAgent


class SA07Guardian(SubAgent):
    agent_id = "SA-07"
    name = "守门与合规"
    question = "这一步能不能放行"
    nominal_latency_ms = 2.0
    gpu_pct = 0.0
    uses_llm = False

    def __init__(self, world):
        super().__init__(world)
        self._frozen = False
        self.freeze_reason = ""
        self.freeze_evidence: dict[str, Any] | None = None
        self.missed_seams = 0
        self.confidence_declining = False
        self._confidence_history: list[float] = []
        self.heartbeats: dict[str, int] = {}
        self._last_beat_ms: dict[str, float] = {}
        self.decision_log: list[dict[str, Any]] = []
        self.veto_log: list[dict[str, Any]] = []
        self.freeze_log: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ 分发
    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        if "gate_context" in task_input:
            decision = self.evaluate_and_authorize(task_input["gate_context"])
            return AgentResult(outputs={"decision": decision.to_dict(), "allowed": decision.allowed})
        return AgentResult(status="error", annotation="SA-07 未提供 gate_context")

    # ------------------------------------------------------------ 心跳/结果观测
    def beat(self, agent_or_channel: str) -> None:
        self.heartbeats[agent_or_channel] = self.heartbeats.get(agent_or_channel, 0) + 1
        self._last_beat_ms[agent_or_channel] = self.clock.now_ms()

    def observe_result(self, weld_payload: dict[str, Any]) -> list[str]:
        """每条 weld.result 到达后的安全观测：红线二偏差与 G7 置信度趋势。"""
        freezes: list[str] = []
        self.missed_seams = 0
        msg = check_bias_freeze(weld_payload.get("bias_mm"))
        if msg:
            self.freeze(
                "R-2_bias_exceeded",
                {"seam_id": weld_payload.get("seam_id"), "bias_mm": weld_payload.get("bias_mm"), "message": msg},
            )
            freezes.append(msg)
        conf = weld_payload.get("confidence")
        if conf is not None:
            self._confidence_history.append(float(conf))
            self._confidence_history = self._confidence_history[-4:]
            hist = self._confidence_history
            if len(hist) >= 3 and hist[-1] < hist[-2] < hist[-3]:
                self.confidence_declining = True
                self.freeze("G7_watchdog:confidence_declining", {"history": list(hist)})
                freezes.append("G7_watchdog:confidence_declining")
        return freezes

    def on_missed_seam(self) -> None:
        """检测失联计数：连续 >3 缝缺失判定 → G7 冻结全部写入。"""
        self.missed_seams += 1
        if self.missed_seams > 3:
            self.freeze(
                "G7_watchdog:detection_lost_over_3_seams",
                {"missed_seams": self.missed_seams},
            )

    # ------------------------------------------------------------ 冻结 / 复位
    def is_frozen(self) -> bool:
        return self._frozen

    def freeze(self, reason: str, evidence: dict[str, Any] | None = None) -> None:
        if self._frozen:
            return
        self._frozen = True
        self.freeze_reason = reason
        self.freeze_evidence = dict(evidence or {})
        now = self.clock.now_ms()
        self.freeze_log.append({"reason": reason, "evidence": dict(self.freeze_evidence), "at_ms": now})
        self.world.audit.append(
            "SA-07", "guardian.freeze",
            trace_key=str(self.freeze_evidence.get("trace_key", "")),
            evidence_id=str(self.freeze_evidence.get("evidence_id", "")),
            executed_at_ms=now,
            detail={"reason": reason, "evidence": self.freeze_evidence},
        )

    def manual_reset(self, approver: str, note: str = "") -> None:
        """人工复位（R-3 / 冻结解除）：必须由授权人签认。"""
        if not approver:
            raise ApprovalError("人工复位必须由授权人签认（approver 不能为空）")
        self._frozen = False
        self.freeze_reason = ""
        self.freeze_evidence = None
        self.missed_seams = 0
        self.confidence_declining = False
        self._confidence_history.clear()
        self.world.audit.append(
            "SA-07", "guardian.manual_reset", executed_at_ms=self.clock.now_ms(),
            detail={"approver": approver, "note": note},
        )

    def watchdog_state(self) -> WatchdogState:
        return WatchdogState(
            frozen=self._frozen,
            reason=self.freeze_reason,
            missed_seams=self.missed_seams,
            confidence_declining=self.confidence_declining,
            heartbeats=dict(self.heartbeats),
        )

    # ------------------------------------------------------------ 门控执行
    def evaluate_and_authorize(self, gate_ctx: GateContext) -> GateDecision:
        now = self.clock.now_ms()
        if self._frozen:
            reason = f"watchdog_frozen:{self.freeze_reason}"
            out = GateOutcome(
                "G7", False, "REJECT", reason,
                {"frozen": True, "reason": self.freeze_reason, "evidence": self.freeze_evidence},
            )
            decision = GateDecision(
                False, "REJECT", reason, dict(gate_ctx.candidate), outcomes=[out],
                evidence={"gates": [out.to_dict()], "frozen": True, "rejected_by": "SA-07"},
            )
        else:
            decision = evaluate_gates(gate_ctx)
        if decision.freeze_requested:
            self.freeze(
                decision.reason,
                {"trace_key": gate_ctx.trace_key, "seam_id": gate_ctx.seam_id, "gates": decision.evidence},
            )
        record = {
            "seam_id": gate_ctx.seam_id, "trace_key": gate_ctx.trace_key,
            "decision": decision.to_dict(), "level": gate_ctx.level, "at_ms": now,
        }
        self.decision_log.append(record)
        if not decision.allowed:
            self.veto_log.append({
                "seam_id": gate_ctx.seam_id, "trace_key": gate_ctx.trace_key,
                "decision": decision.decision, "reason": decision.reason, "at_ms": now,
            })
        self.world.audit.append(
            "SA-07", "gates.decision",
            trace_key=gate_ctx.trace_key,
            contract_version=f"param.applied/{CURRENT_VERSIONS['param.applied']}",
            executed_at_ms=now,
            detail={
                "seam_id": gate_ctx.seam_id, "level": gate_ctx.level,
                "allowed": decision.allowed, "decision": decision.decision,
                "reason": decision.reason, "freeze_requested": decision.freeze_requested,
                "gates": [o.gate for o in decision.outcomes],
            },
        )
        return decision

    def note_applied(self, seam_id: str, effective: dict[str, float],
                     baseline: dict[str, float]) -> dict[str, float]:
        """写入成功后跟踪累计偏移（红线三二次校验）。"""
        offs = cumulative_offsets(effective, baseline)
        self.world.audit.append(
            "SA-07", "guardian.applied_tracking", executed_at_ms=self.clock.now_ms(),
            detail={"seam_id": seam_id, "cumulative_offsets": offs},
        )
        for dim, val in offs.items():
            if dim in PCT_DIMS and abs(val) >= CUMULATIVE_OFFSET_LIMIT_PCT:
                self.freeze(
                    f"cumulative_offset_8pct:{dim}:{val:.2f}%",
                    {"seam_id": seam_id, "offsets": offs},
                )
        return offs

    def check_auth_token(self, token, *, level: str, changes: dict[str, float]) -> tuple[bool, str]:
        if token is None:
            return False, "auth_required:manual_confirm_queue"
        return validate_token(token, level=level, changes=changes, now_ms=self.clock.now_ms())
