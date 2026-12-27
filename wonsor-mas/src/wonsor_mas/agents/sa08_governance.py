"""SA-08 数据治理（天级，L0–L3 体检 / L4 版本决定）。

- 数据体检：焊缝档案完整性、拒判率、置信度分布、试验库样本与挂起、审计哈希链；
- 漂移告警：拒判率/置信度下降/偏差超限 → drift.alert（事件固定 DAG 路由第 3 条）；
- 模型版本生命周期决定（离线 L4）：进入灰度 / 维持现役；可触发回滚且回滚优先于在线优化；
- 可主动触发重标定，优先于在线优化任务。
"""
from __future__ import annotations

from typing import Any

from ..contracts import CURRENT_VERSIONS, make_message
from ..core.errors import NoActiveModelError
from ..core.ids import new_evidence_id, new_id
from .base import AgentResult, SubAgent

REJECT_RATE_THRESHOLD = 0.15
CONFIDENCE_DROP_THRESHOLD = 0.20
CALIBRATION_MIN_SAMPLES = 300
GRAY_MAE_LIMIT = 0.15
GRAY_AGREEMENT_LIMIT = 0.90


class SA08Governance(SubAgent):
    agent_id = "SA-08"
    name = "数据治理"
    question = "数据与模型健康吗"
    nominal_latency_ms = 300.0
    gpu_pct = 0.0
    uses_llm = False

    def __init__(self, world):
        super().__init__(world)
        self.version_decisions: list[dict[str, Any]] = []
        self.drift_analyses: list[dict[str, Any]] = []

    def _active_version(self) -> str | None:
        try:
            return self.world.models.active_version()
        except NoActiveModelError:
            return None

    def _policy(self, slot_id: str, default: float) -> float:
        policies = getattr(self.world, "policies", None)
        if policies is None:
            return float(default)
        try:
            return float(policies.value(slot_id, default))
        except (TypeError, ValueError):
            return float(default)

    # ------------------------------------------------------------------ 分发
    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        kind = task_input.get("kind")
        trace_key = ctx.get("trace_key", "")
        if kind == "health_check":
            return AgentResult(outputs={"health": self.health_check()})
        if kind == "drift_evaluate":
            msg = self.evaluate_drift(
                task_input.get("metrics") or {}, model_version=task_input.get("model_version"),
                window=task_input.get("window", "1h"), trace_key=trace_key,
                task_id=ctx.get("task_id"),
            )
            return AgentResult(outputs={"alert": msg.payload, "message": msg}, messages=[msg])
        if kind == "drift_analyze":
            analysis = self.drift_analyze(task_input.get("alert") or {})
            return AgentResult(outputs={"analysis": analysis})
        if kind == "version_decision":
            decision = self.decide_model_version(
                task_input["candidate_version"], task_input.get("metrics") or {},
            )
            return AgentResult(outputs={"version_decision": decision})
        if kind == "rollback":
            target = self.rollback(task_input.get("target_version"), task_input.get("reason", ""))
            return AgentResult(outputs={"rolled_back_to": target})
        return AgentResult(status="error", annotation=f"SA-08 未知任务类型: {kind}")

    # ------------------------------------------------------------ 数据体检
    def health_check(self) -> dict[str, Any]:
        archive = self.world.archive
        seam_ids = archive.seam_ids()
        comp_scores = []
        for sid in seam_ids:
            comp = archive.field_completeness(sid)
            comp_scores.append(sum(1 for v in comp.values() if v) / max(1, len(comp)))
        archive_completeness = round(sum(comp_scores) / len(comp_scores), 4) if comp_scores else 0.0
        concls = archive.judgement_conclusions()
        verdict_counts: dict[str, int] = {}
        confidences: list[float] = []
        for c in concls:
            payload = c.get("payload") or {}
            v = payload.get("verdict", "UNKNOWN")
            verdict_counts[v] = verdict_counts.get(v, 0) + 1
            if payload.get("confidence") is not None:
                confidences.append(float(payload["confidence"]))
        total_j = sum(verdict_counts.values())
        reject_rate = round(verdict_counts.get("REJECT", 0) / total_j, 4) if total_j else 0.0
        suspect_rate = round(verdict_counts.get("SUSPECT", 0) / total_j, 4) if total_j else 0.0
        mean_conf = round(sum(confidences) / len(confidences), 4) if confidences else None
        return {
            "seams": len(seam_ids),
            "judgements": total_j,
            "archive_completeness": archive_completeness,
            "verdict_counts": verdict_counts,
            "reject_rate": reject_rate,
            "suspect_rate": suspect_rate,
            "mean_confidence": mean_conf,
            "experiment_samples": self.world.experiments.sample_count(),
            "pending_samples": self.world.experiments.pending_count(),
            "active_model": self._active_version(),
            "model_versions": self.world.models.all_versions(),
            "audit_intact": self.world.audit.verify_integrity(),
            "audit_records": self.world.audit.count(),
            "surface_valid": not self.world.surfaces.invalid,
        }

    # ------------------------------------------------------------ 漂移告警
    def evaluate_drift(self, metrics: dict[str, Any] | None, *, model_version: str | None = None,
                       window: str = "1h", trace_key: str = "", task_id: str | None = None,
                       evidence_id: str | None = None):
        metrics = metrics or {}
        if "metric" in metrics and "value" in metrics:
            metric = metrics["metric"]
            value = metrics["value"]
            threshold = metrics.get("threshold", 0.0)
            severity = metrics.get("severity", "medium")
        else:
            metric, value, threshold, severity = "none", 0.0, 0.0, "low"
            reject_rate = metrics.get("reject_rate")
            mean_conf = metrics.get("mean_confidence")
            base_conf = metrics.get("baseline_confidence")
            bias = metrics.get("bias_mm")
            reject_rate_threshold = self._policy(
                "policy:SA-08:drift_reject_rate", REJECT_RATE_THRESHOLD,
            )
            confidence_drop_threshold = self._policy(
                "policy:SA-08:drift_confidence_drop", CONFIDENCE_DROP_THRESHOLD,
            )
            if reject_rate is not None and float(reject_rate) > reject_rate_threshold:
                metric, value, threshold = "reject_rate", float(reject_rate), reject_rate_threshold
                severity = "high" if float(reject_rate) > 0.3 else "medium"
            elif bias is not None and abs(float(bias)) > 0.1:
                metric, value, threshold, severity = "bias_mm", float(bias), 0.1, "high"
            elif (mean_conf is not None and base_conf is not None
                  and (float(base_conf) - float(mean_conf)) > confidence_drop_threshold):
                metric = "confidence_drop"
                value = round(float(base_conf) - float(mean_conf), 4)
                threshold, severity = confidence_drop_threshold, "medium"
        payload = {
            "alert_id": new_id("DRIFT"),
            "metric": metric,
            "value": value,
            "threshold": threshold,
            "window": window,
            "severity": severity,
            "model_version": model_version or self._active_version() or "",
        }
        msg = make_message(
            "drift.alert", CURRENT_VERSIONS["drift.alert"], payload,
            producer="SA-08", trace_key=trace_key, task_id=task_id,
            created_at_ms=self.clock.now_ms(),
            idempotency_key=f"drift.alert:{payload['alert_id']}",
            evidence_id=evidence_id or new_evidence_id(),
        )
        return msg

    def drift_analyze(self, alert: dict[str, Any]) -> dict[str, Any]:
        """复核告警：判断是否模型退化；严重退化则请求回滚（优先于在线优化任务）。"""
        metric = str(alert.get("metric", ""))
        severity = str(alert.get("severity", "medium"))
        model_version = alert.get("model_version") or self._active_version()
        health = self.health_check()
        target_version: str | None = None
        rollback_requested = False
        if severity == "high" and any(
            k in metric for k in ("confidence", "reject", "bias", "drift", "penetration")
        ):
            recommendation = "rollback"
            prev = self.world.models.previous_retained_version()
            active = self._active_version()
            if prev is not None and prev != active:
                self.world.models.request_rollback(
                    prev, f"drift:{metric}:{alert.get('value')} severity={severity}", writer="SA-08",
                )
                rollback_requested = True
                target_version = prev
        else:
            recommendation = "threshold_adjust"
        analysis = {
            "metric": metric, "value": alert.get("value"), "threshold": alert.get("threshold"),
            "severity": severity, "model_version": model_version,
            "recommendation": recommendation,
            "rollback_requested": rollback_requested,
            "target_version": target_version,
            "health": health,
        }
        self.drift_analyses.append(analysis)
        self.world.audit.append(
            "SA-08", "drift.analyze", executed_at_ms=self.clock.now_ms(),
            detail={
                "metric": metric, "severity": severity, "recommendation": recommendation,
                "rollback_requested": rollback_requested, "target_version": target_version,
            },
        )
        return analysis

    # ------------------------------------------------------------ 版本决定
    def decide_model_version(self, candidate_version: str,
                             metrics: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.world.has("SA-08", "version_decision"):
            return {
                "decision": "无权限", "candidate_version": candidate_version,
                "metrics_ok": False, "reason": "权限拒绝：SA-08 不具备 version_decision 能力",
            }
        metrics = metrics or {}
        mae = metrics.get("mae_mm")
        agreement = metrics.get("agreement")
        n = int(metrics.get("sample_count", 0) or 0)
        metrics_ok = (
            mae is not None and float(mae) <= GRAY_MAE_LIMIT
            and agreement is not None and float(agreement) >= GRAY_AGREEMENT_LIMIT
            and n >= CALIBRATION_MIN_SAMPLES
        )
        if metrics_ok:
            self.world.models.mark_gray(
                candidate_version, writer="SA-08", reason="calibration_review_passed",
            )
            result = {
                "decision": "进入灰度", "candidate_version": candidate_version,
                "metrics_ok": True,
                "reason": f"MAE={mae}≤{GRAY_MAE_LIMIT}, 一致率={agreement}≥{GRAY_AGREEMENT_LIMIT}, 样本量={n}≥{CALIBRATION_MIN_SAMPLES}",
            }
        else:
            try:
                self.world.models.retire(candidate_version, writer="SA-08", reason="calibration_review_failed")
            except KeyError:
                pass
            result = {
                "decision": "维持现役", "candidate_version": candidate_version,
                "metrics_ok": False,
                "reason": f"未达灰度门槛（MAE≤{GRAY_MAE_LIMIT}、一致率≥{GRAY_AGREEMENT_LIMIT}、样本量≥{CALIBRATION_MIN_SAMPLES}）：{metrics}",
            }
        self.version_decisions.append(result)
        self.world.audit.append(
            "SA-08", "model.version_decision", executed_at_ms=self.clock.now_ms(),
            detail=result,
        )
        return result

    # ------------------------------------------------------------ 回滚
    def rollback(self, target_version: str | None = None, reason: str = "") -> str:
        if target_version is None:
            target_version = self.world.models.previous_retained_version()
        if target_version is None:
            raise ValueError("没有可回滚的历史版本")
        self.world.models.rollback(target_version, writer="SA-08", reason=reason)
        self.world.audit.append(
            "SA-08", "model.rollback", executed_at_ms=self.clock.now_ms(),
            detail={"target_version": target_version, "reason": reason},
        )
        return target_version

    def complete_pending_rollback(self) -> str | None:
        target = self.world.models.complete_pending_rollback(writer="SA-08")
        if target is not None:
            self.world.audit.append(
                "SA-08", "model.rollback_completed", executed_at_ms=self.clock.now_ms(),
                detail={"target_version": target},
            )
        return target
