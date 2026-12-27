"""自进化引擎：反馈采集、候选生成、影子评估、转正/回滚与持久化编排。

红线一：在线只读现役版本；反馈采集完成后，若开启 auto_trigger 且槽位反馈达到阈值，
可在离线/影子路径内自动推进候选生成与影子评估（转正仍受 auto_promote 与令牌/双签
约束，未启用 auto_promote 时不会自动转正）。候选创建/评估/转正/回滚仍由 SA-05 / SA-08
执行，自动触发异常被隔离并审计，不影响主任务与产线主预算。
"""
from __future__ import annotations

import copy
from typing import Any

from ..core.errors import SingleWriterViolation
from ..core.ids import new_id
from ..governance.auth import EVOLUTION_SIGNERS, validate_evolution_token
from .budget import OFFLINE_BUDGET_NAME, OFFLINE_BUDGET_SPECS
from .evaluator import ShadowEvaluator
from .feedback import FeedbackLedger, record_matches_slot
from .guard import EvolutionGuard
from .proposer import BoundedMutatorProposer
from .registry import (
    EvolutionRegistry,
    PolicyRegistry,
    PromptRegistry,
    WRITER_LIFECYCLE,
    WRITER_PUBLISH,
)
from .schema import SLOT_SPECS, Candidate
from .store import EvolutionStore

_WRITER_PUBLISH = WRITER_PUBLISH
_WRITER_LIFECYCLE = WRITER_LIFECYCLE


class EvolutionEngine:
    def __init__(
        self,
        clock=None,
        *,
        registry: EvolutionRegistry | None = None,
        audit=None,
        store: EvolutionStore | None = None,
        approvals=None,
        auto_promote: bool = False,
        auto_trigger: bool = True,
        proposer=None,
        feedback_threshold_prompt: int = 30,
        feedback_threshold_policy: int = 100,
    ):
        self.clock = clock
        self.store = store if store is not None else EvolutionStore(None, clock=clock)
        if self.store.clock is None:
            self.store.clock = clock
        self.registry = (
            registry if registry is not None
            else EvolutionRegistry(clock, store=self.store)
        )
        self.audit = audit
        self.approvals = approvals
        self.auto_promote = bool(auto_promote)
        self.auto_trigger = bool(auto_trigger)
        self.prompts = PromptRegistry(self.registry)
        self.policies = PolicyRegistry(self.registry)
        self.feedback = FeedbackLedger(clock)
        self.guard = EvolutionGuard(self.registry)
        self.evaluator = ShadowEvaluator(
            clock, self.registry, self.prompts, self.policies, audit=audit,
        )
        self.proposer = proposer if proposer is not None else BoundedMutatorProposer()
        self.feedback_threshold_prompt = int(feedback_threshold_prompt)
        self.feedback_threshold_policy = int(feedback_threshold_policy)
        self.candidates: dict[str, Candidate] = {}
        self.candidate_order: list[str] = []
        self.manual_queue: list[dict] = []
        self.offline_budget_overrides: dict[str, Any] = {}
        self.auto_trigger_watermarks: dict[str, int] = {}
        self._task_evidence: dict[str, dict] = {}
        self._auto_triggering: bool = False
        self.tampered: bool = False
        self._restore()

    # ------------------------------------------------------------------ 基础
    def _now(self) -> float:
        return self.clock.now_ms() if self.clock is not None else 0.0

    def _audit(self, actor: str, action: str, detail: dict | None = None,
               trace_key: str = "") -> None:
        if self.audit is None:
            return
        try:
            self.audit.append(
                actor, action, trace_key=trace_key, executed_at_ms=self._now(),
                detail=copy.deepcopy(detail or {}),
            )
        except Exception:  # noqa: BLE001 - 审计失败不影响主流程，但绝不改写其他状态
            pass

    def _persist(self) -> None:
        if self.store.disabled:
            return
        if not self.store.has_persistence:
            return
        self.store.write_snapshot(self.export_state())

    def _threshold(self, spec) -> int:
        if spec.kind == "prompt":
            return self.feedback_threshold_prompt
        return self.feedback_threshold_policy

    # ------------------------------------------------------------------ 状态导出/恢复
    def export_state(self) -> dict:
        return {
            "registry": self.registry.export_state(),
            "feedback": self.feedback.export_records(),
            "candidates": [c.to_dict() for c in self.candidates.values()],
            "candidate_order": list(self.candidate_order),
            "manual_queue": copy.deepcopy(self.manual_queue),
            "offline_budget_overrides": copy.deepcopy(self.offline_budget_overrides),
            "auto_trigger_watermarks": dict(self.auto_trigger_watermarks),
        }

    def load_state(self, state: dict) -> None:
        reg_state = state.get("registry")
        if isinstance(reg_state, dict):
            self.registry.load_state(reg_state)
        self.feedback.load_records(list(state.get("feedback") or []))
        self.candidates = {}
        self.candidate_order = []
        for raw in state.get("candidates") or []:
            try:
                cand = Candidate.from_dict(raw)
            except (KeyError, TypeError):
                continue
            self.candidates[cand.candidate_id] = cand
            self.candidate_order.append(cand.candidate_id)
        order = list(state.get("candidate_order") or [])
        if order:
            ordered = [cid for cid in order if cid in self.candidates]
            ordered += [cid for cid in self.candidate_order if cid not in ordered]
            self.candidate_order = ordered
        self.manual_queue = copy.deepcopy(list(state.get("manual_queue") or []))
        self.offline_budget_overrides = copy.deepcopy(
            dict(state.get("offline_budget_overrides") or {})
        )
        raw_marks = state.get("auto_trigger_watermarks") or {}
        marks: dict[str, int] = {}
        if isinstance(raw_marks, dict):
            for sid, value in raw_marks.items():
                try:
                    marks[str(sid)] = int(value)
                except (TypeError, ValueError):
                    continue
        self.auto_trigger_watermarks = marks

    def _restore(self) -> None:
        if not self.store.has_persistence:
            return
        info = self.store.inspect()
        if info.get("tampered"):
            self.tampered = True
            self._audit(
                "EVOLUTION", "evolution.store.tampered",
                {
                    "directory": str(self.store.directory),
                    "error": info.get("error", ""),
                },
            )
            return
        snapshot = info.get("snapshot")
        snap_seq = self.store.snapshot_seq(snapshot)
        replayed = 0
        if isinstance(snapshot, dict) and isinstance(snapshot.get("state"), dict):
            self.load_state(snapshot["state"])
        for rec in info.get("events") or []:
            try:
                seq = int(rec.get("seq", 0))
            except (TypeError, ValueError):
                continue
            if seq <= snap_seq:
                continue
            self._replay_event(rec.get("event_type", ""), rec.get("payload") or {})
            replayed += 1
        if replayed:
            self._audit(
                "EVOLUTION", "evolution.store.restored",
                {"events_replayed": replayed, "event_count": self.store.event_count()},
            )

    def _replay_event(self, event_type: str, payload: dict) -> None:
        if event_type == "registry.create":
            record = payload.get("record")
            if isinstance(record, dict) and "version_id" in record:
                self.registry.apply_record(record)
        elif event_type == "registry.update":
            self.registry.apply_update(payload)
        elif event_type == "feedback.append":
            record = payload.get("record")
            if isinstance(record, dict):
                self.feedback.append_existing(record)
        elif event_type == "candidate.upsert":
            raw = payload.get("candidate")
            if isinstance(raw, dict) and "candidate_id" in raw:
                try:
                    cand = Candidate.from_dict(raw)
                except (KeyError, TypeError):
                    return
                self.candidates[cand.candidate_id] = cand
                if cand.candidate_id not in self.candidate_order:
                    self.candidate_order.append(cand.candidate_id)
        elif event_type == "manual_queue.add":
            entry = payload.get("entry")
            if isinstance(entry, dict) and entry.get("candidate_id"):
                self._queue_upsert(copy.deepcopy(entry))
        elif event_type == "manual_queue.remove":
            cid = payload.get("candidate_id")
            self.manual_queue = [e for e in self.manual_queue if e.get("candidate_id") != cid]
        elif event_type == "auto_trigger.done":
            sid = str(payload.get("slot_id") or "")
            try:
                count = int(payload.get("feedback_count"))
            except (TypeError, ValueError):
                return
            if sid:
                prev = self.auto_trigger_watermarks.get(sid)
                self.auto_trigger_watermarks[sid] = count if prev is None else max(prev, count)

    # ------------------------------------------------------------------ 任务证据
    def note_task_evidence(self, task_id: Any, key: str, data: Any) -> None:
        """登记当前任务执行期间的轻量被动证据（仅内存，随后续任务反馈合并消费）。"""
        tid = str(task_id or "")
        if not tid or not key:
            return
        bucket = self._task_evidence.setdefault(tid, {})
        key = str(key)
        if isinstance(data, dict) and isinstance(bucket.get(key), dict):
            merged = dict(bucket[key])
            merged.update(copy.deepcopy(data))
            bucket[key] = merged
        else:
            bucket[key] = copy.deepcopy(data)

    def pop_task_evidence(self, task_id: Any) -> dict:
        tid = str(task_id or "")
        if not tid:
            return {}
        return self._task_evidence.pop(tid, {})

    # ------------------------------------------------------------------ 反馈
    def record_feedback(self, kind: str, **payload: Any) -> dict:
        active_versions = {
            "prompt": self.registry.prompt_set_version(),
            "policy": self.registry.policy_set_version(),
        }
        slot_id = str(payload.get("slot_id") or "")
        active_version = ""
        if slot_id and self.registry.has_slot(slot_id):
            try:
                active_version = self.registry.active_version(slot_id)
            except KeyError:
                active_version = ""
        if "active_version" not in payload:
            payload["active_version"] = active_version
        if "active_versions" not in payload:
            payload["active_versions"] = active_versions
        rec = self.feedback.append(kind, **payload)
        self.store.append_event("feedback.append", {"record": rec})
        self._audit(
            "EVOLUTION", "evolution.feedback",
            {
                "feedback_id": rec.get("feedback_id"),
                "kind": rec.get("kind"),
                "target": rec.get("target", ""),
                "slot_id": rec.get("slot_id", ""),
            },
            trace_key=str(rec.get("trace_key") or ""),
        )
        self._persist()
        if self.auto_trigger:
            try:
                self._auto_trigger_after_feedback(rec)
            except Exception as exc:  # noqa: BLE001 - 自动触发失败不得影响反馈记录与主任务
                self._audit(
                    "EVOLUTION", "evolution.auto_trigger_failed",
                    {
                        "feedback_id": rec.get("feedback_id", ""),
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
        return rec

    def set_auto_trigger(self, enabled: bool) -> None:
        """开/关实时自动触发（仅影响后续反馈的阈值推进，不影响手动 tick）。"""
        self.auto_trigger = bool(enabled)

    def _auto_trigger_after_feedback(self, rec: dict) -> list[dict]:
        """反馈达到阈值后在离线/影子路径推进候选与影子评估，异常隔离。

        水位规则：每个槽位首次达阈值触发；此后同一槽位需再新增至少一个阈值窗口
        （提示词 30 / 策略 100）的相关反馈才会再次自动触发，避免逐条反馈重复生成候选。
        """
        if not self.auto_trigger or self._auto_triggering:
            return []
        self._auto_triggering = True
        try:
            matched: list[str] = []
            for sid in self.registry.slot_ids():
                if record_matches_slot(rec, self.registry.slot(sid)):
                    matched.append(sid)
            if not matched:
                return []
            analyses = self.analyze(matched)
            due: list[tuple[str, int, int]] = []
            for sid in matched:
                info = analyses[sid]
                total = int(info["related_feedback"])
                threshold = int(info["threshold"])
                if not info["ready"]:
                    continue
                last = self.auto_trigger_watermarks.get(sid)
                if last is not None and total < last + threshold:
                    continue
                due.append((sid, total, threshold))
            outputs: list[dict] = []
            for sid, total, threshold in due:
                self.auto_trigger_watermarks[sid] = total
                status = "ok"
                error = ""
                results: list[dict] = []
                try:
                    results = self.tick([sid])
                except Exception as exc:  # noqa: BLE001 - 单槽位失败不影响其他槽位与主任务
                    status = "failed"
                    error = f"{type(exc).__name__}: {exc}"
                    self._audit(
                        "EVOLUTION", "evolution.auto_trigger_failed",
                        {
                            "slot_id": sid,
                            "feedback_count": total,
                            "threshold": threshold,
                            "error": error,
                        },
                    )
                candidate_ids = [
                    r.get("candidate_id") for r in results if r.get("candidate_id")
                ]
                statuses = [r.get("status") for r in results]
                if status == "ok":
                    self._audit(
                        "EVOLUTION", "evolution.auto_triggered",
                        {
                            "slot_id": sid,
                            "feedback_count": total,
                            "threshold": threshold,
                            "candidate_ids": candidate_ids,
                            "statuses": statuses,
                        },
                    )
                self.store.append_event(
                    "auto_trigger.done",
                    {
                        "slot_id": sid,
                        "feedback_count": total,
                        "threshold": threshold,
                        "status": status,
                        "error": error,
                        "candidate_ids": candidate_ids,
                    },
                )
                self._persist()
                entry = {
                    "slot_id": sid,
                    "feedback_count": total,
                    "threshold": threshold,
                    "status": status,
                    "candidate_ids": candidate_ids,
                    "results": results,
                }
                if error:
                    entry["error"] = error
                outputs.append(entry)
            return outputs
        except Exception as exc:  # noqa: BLE001 - 自动触发任何异常均不得外溢
            self._audit(
                "EVOLUTION", "evolution.auto_trigger_failed",
                {
                    "feedback_id": rec.get("feedback_id", ""),
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            return []
        finally:
            self._auto_triggering = False

    @staticmethod
    def _task_kind(task) -> str:
        event_type = getattr(task, "event_type", "") or ""
        path = list(getattr(task, "path", []) or [])
        if event_type == "knowledge.query":
            return "qa"
        if event_type == "judgement.ng":
            return "finalize_8d"
        if event_type == "drift.alert":
            return "drift"
        if event_type == "calibration.done":
            return "calibration"
        if event_type == "weld.result":
            return "anomaly" if "SA-03" in path else "weld"
        return event_type or "other"

    def observe_task(self, task) -> list[dict]:
        """编排器任务完成回调（在线被动采集，只记录不写现役版本）。"""
        if task is None:
            return []
        event_type = getattr(task, "event_type", "") or ""
        task_kind = self._task_kind(task)
        path = list(getattr(task, "path", []) or [])
        result = getattr(task, "result", None) or {}
        value: dict[str, Any] = {
            "status": getattr(task, "status", ""),
            "outcome": result.get("outcome"),
            "degraded": bool(getattr(task, "degraded", False)),
            "budget_exceeded": getattr(task, "status", "") == "aborted",
            "event_type": event_type,
            "task_kind": task_kind,
            "path": path,
        }
        if event_type == "knowledge.query":
            value["certain"] = bool(result.get("certain"))
            if result.get("citations") is not None:
                value["citation_count"] = len(result.get("citations") or [])
            if result.get("query") is not None:
                value["query"] = result.get("query")
        if event_type == "drift.alert":
            alert = result.get("alert") or {}
            value["drift"] = {
                "metric": alert.get("metric"),
                "severity": alert.get("severity"),
                "value": alert.get("value"),
                "threshold": alert.get("threshold"),
                "rolled_back_to": result.get("rolled_back_to"),
            }
        if event_type == "weld.result":
            value["verdict"] = result.get("verdict")
            if result.get("attribution") is not None:
                attribution = result.get("attribution") or {}
                value["attribution_category"] = (
                    attribution.get("category") if isinstance(attribution, dict) else None
                )
        task_id = getattr(task, "task_id", "") or ""
        for ev_key, ev_data in self.pop_task_evidence(task_id).items():
            if isinstance(ev_key, str) and ev_key:
                value[ev_key] = copy.deepcopy(ev_data)
        # 任务摘要反馈（不带显式 slot_id，由 record_matches_slot 按 agent/task_kind 关联）
        rec = self.record_feedback(
            "task",
            target="task",
            trace_key=getattr(task, "trace_key", "") or "",
            evidence=task_id,
            value=value,
            agents=sorted(set(path)),
            task_kind=task_kind,
            event_type=event_type,
            source="orchestrator",
            active_version="",
        )
        records = [rec]
        # 下一缝验证结果反馈（契约消息 verify.done）
        for msg in getattr(task, "messages", []) or []:
            if getattr(msg, "contract", None) != "verify.done":
                continue
            payload = dict(getattr(msg, "payload", {}) or {})
            vrec = self.record_feedback(
                "verify",
                target="SA-04",
                slot_id="policy:SA-04:verify_tolerance_mm",
                trace_key=getattr(task, "trace_key", "") or "",
                evidence=getattr(msg, "evidence_id", "") or task_id,
                value={
                    "seam_id": payload.get("seam_id"),
                    "predicted_mm": payload.get("predicted_mm"),
                    "measured_mm": payload.get("measured_mm"),
                    "converged": payload.get("converged"),
                    "recommendation": payload.get("recommendation"),
                },
                agents=["SA-04"],
                task_kind="verify",
                event_type=event_type,
                source="orchestrator",
            )
            records.append(vrec)
        # 高严重度漂移告警：触发指标恶化自动回滚（回滚优先）
        if event_type == "drift.alert":
            alert = result.get("alert") or {}
            if str(alert.get("severity", "")) == "high":
                try:
                    self.guard_after_activate(
                        {"drift_severity": "high"},
                        reason="high_severity_drift",
                    )
                except Exception:  # noqa: BLE001
                    pass
        return records

    # ------------------------------------------------------------------ 槽位分析
    def analyze(self, slots: list[str] | None = None) -> dict[str, dict]:
        slot_ids = list(slots) if slots is not None else self.registry.slot_ids()
        out: dict[str, dict] = {}
        for slot_id in slot_ids:
            spec = self.registry.slot(slot_id)
            related = self.feedback.related_records(spec)
            degraded = 0
            budget_exceeded = 0
            for rec in related:
                val = rec.get("value")
                if isinstance(val, dict):
                    if val.get("degraded"):
                        degraded += 1
                    if val.get("budget_exceeded"):
                        budget_exceeded += 1
            total = len(related)
            threshold = self._threshold(spec)
            try:
                active = self.registry.active_record(slot_id)
            except KeyError:
                active = {"version_id": "", "content": None}
            out[slot_id] = {
                "slot_id": slot_id,
                "kind": spec.kind,
                "risk_class": spec.risk_class,
                "agent": spec.agent,
                "description": spec.description,
                "feedback_task_keys": list(spec.feedback_task_keys),
                "active_version": active["version_id"],
                "active_content": active["content"],
                "related_feedback": total,
                "threshold": threshold,
                "ready": total >= threshold,
                "feedback_stats": {
                    "total": total,
                    "task_records": sum(1 for r in related if r.get("kind") == "task"),
                    "degraded": degraded,
                    "budget_exceeded": budget_exceeded,
                    "degraded_rate": round(degraded / total, 4) if total else 0.0,
                    "budget_exceeded_rate": round(budget_exceeded / total, 4) if total else 0.0,
                },
            }
        return out

    # ------------------------------------------------------------------ 候选
    def get_candidate(self, candidate_id: str) -> dict:
        cand = self.candidates.get(candidate_id)
        if cand is None:
            raise KeyError(f"未知进化候选: {candidate_id}")
        return cand.to_dict()

    def _emit_candidate(self, cand: Candidate) -> None:
        self.candidates[cand.candidate_id] = cand
        if cand.candidate_id not in self.candidate_order:
            self.candidate_order.append(cand.candidate_id)
        self.store.append_event("candidate.upsert", {"candidate": cand.to_dict()})

    def create_candidate(
        self,
        slot_id: str,
        content: Any,
        *,
        rationale: str = "",
        evidence: list[str] | None = None,
        actor: str = "SA-05",
    ) -> dict:
        if actor != _WRITER_PUBLISH:
            raise SingleWriterViolation(
                f"进化候选只能由 SA-05 创建（操作者={actor}，单一写者/红线一）"
            )
        has_slot = self.registry.has_slot(slot_id)
        spec = self.registry.slot(slot_id) if has_slot else None
        risk_class = spec.risk_class if spec is not None else "C"
        base_version = ""
        base_content = None
        if has_slot:
            try:
                base = self.registry.active_record(slot_id)
                base_version = base["version_id"]
                base_content = base["content"]
            except KeyError:
                base_version = ""
        verdict = self.guard.validate_content(slot_id, content, base_content=base_content)
        now = self._now()
        if not verdict.allowed:
            cand = Candidate(
                candidate_id=new_id("CAND"),
                slot_id=slot_id,
                risk_class=risk_class,
                base_version=base_version,
                candidate_version="",
                proposed_content=copy.deepcopy(content),
                rationale=rationale,
                evidence=list(evidence or []),
                created_at_ms=now,
                created_by=actor,
                status="rejected",
                guard=verdict.to_dict(),
            )
            self._emit_candidate(cand)
            self._audit(
                actor, "evolution.guard.rejected",
                {
                    "candidate_id": cand.candidate_id,
                    "slot_id": slot_id,
                    "risk_class": risk_class,
                    "reason": verdict.reason,
                    "detail": verdict.detail,
                },
            )
            self._persist()
            return cand.to_dict()

        version_rec = self.registry.publish_version(
            slot_id, content, author=actor, parent_version=base_version or None,
            evidence=list(evidence or []), note=rationale,
        )
        version_id = version_rec["version_id"]
        delta = self.guard.candidate_delta(slot_id, content)
        cand = Candidate(
            candidate_id=version_id,
            slot_id=slot_id,
            risk_class=risk_class,
            base_version=base_version,
            candidate_version=version_id,
            proposed_content=copy.deepcopy(content),
            rationale=rationale,
            evidence=list(evidence or []),
            created_at_ms=now,
            created_by=actor,
            status="created",
            guard=verdict.to_dict(),
        )
        self._emit_candidate(cand)
        self._audit(
            actor, "evolution.candidate.created",
            {
                "candidate_id": cand.candidate_id,
                "slot_id": slot_id,
                "candidate_version": version_id,
                "base_version": base_version,
                "risk_class": risk_class,
                "delta": delta,
            },
        )
        self._persist()
        return cand.to_dict()

    def evaluate_candidate(self, candidate_id: str) -> dict:
        cand = self.candidates.get(candidate_id)
        if cand is None:
            raise KeyError(f"未知进化候选: {candidate_id}")
        if cand.status == "rejected":
            return {
                "candidate_id": candidate_id,
                "slot_id": cand.slot_id,
                "status": "rejected",
                "passed": False,
                "reason": "guard_rejected",
                "candidate": cand.to_dict(),
            }
        if cand.status == "promoted":
            report = dict(cand.eval_report or {})
            return {
                "candidate_id": candidate_id,
                "slot_id": cand.slot_id,
                "status": "promoted",
                "passed": bool(report.get("passed", True)),
                **self._report_summary(report),
                "report": report,
                "candidate": cand.to_dict(),
            }
        spec = self.registry.slot(cand.slot_id)
        try:
            active_rec = self.registry.active_record(cand.slot_id)
        except KeyError:
            active_rec = None
        base_rec = active_rec
        if base_rec is None:
            base_rec = self.registry.get(cand.base_version)
        cand_rec = self.registry.get(cand.candidate_version)
        related = self.feedback.related_records(spec)
        report = self.evaluator.evaluate(
            candidate_id=candidate_id,
            slot_id=cand.slot_id,
            candidate_content=cand.proposed_content,
            candidate_version=cand_rec["version_id"],
            candidate_hash=cand_rec["content_hash"],
            active_version=base_rec["version_id"],
            active_content=base_rec["content"],
            active_hash=base_rec["content_hash"],
            feedback_count=len(related),
            budget_overrides=copy.deepcopy(self.offline_budget_overrides) or None,
        )
        passed = bool(report.get("passed"))
        cand.eval_report = report
        cand.run_count = int(cand.run_count) + 1
        cand.evaluated_at_ms = self._now()
        cand.status = "shadow_passed" if passed else "shadow_failed"
        self._emit_candidate(cand)
        self._audit(
            actor="SA-05", action="evolution.eval.completed",
            detail={
                "candidate_id": candidate_id,
                "slot_id": cand.slot_id,
                "passed": passed,
                "hard_failures": list(report.get("hard_failures") or []),
                "regressions": list(report.get("regressions") or []),
                "delta": report.get("delta"),
                "annotation": report.get("annotation", ""),
            },
        )
        if "budget_exceeded" in (report.get("hard_failures") or []):
            self._audit(
                actor="SA-05", action="evolution.budget_exceeded",
                detail={
                    "candidate_id": candidate_id,
                    "slot_id": cand.slot_id,
                    "budget": report.get("budget"),
                    "annotation": report.get("annotation", ""),
                },
            )
        self.store.write_report(candidate_id, report)
        self._persist()
        return {
            "candidate_id": candidate_id,
            "slot_id": cand.slot_id,
            "status": cand.status,
            "passed": passed,
            **self._report_summary(report),
            "report": report,
            "candidate": cand.to_dict(),
        }

    @staticmethod
    def _report_summary(report: dict) -> dict:
        return {
            "hard_failures": list(report.get("hard_failures") or []),
            "regressions": list(report.get("regressions") or []),
            "delta": dict(report.get("delta") or {}),
            "annotation": report.get("annotation", ""),
            "active_metrics": dict(report.get("active_metrics") or {}),
            "candidate_metrics": dict(report.get("candidate_metrics") or {}),
        }

    def tick(
        self,
        slots: list[str] | None = None,
        *,
        proposer=None,
        max_candidates: int = 5,
    ) -> list[dict]:
        slot_ids = list(slots) if slots is not None else self.registry.slot_ids()
        proposer_obj = proposer if proposer is not None else self.proposer
        results: list[dict] = []
        for slot_id in slot_ids:
            spec = self.registry.slot(slot_id)
            analysis = self.analyze([slot_id])[slot_id]
            if not analysis["ready"]:
                results.append({
                    "slot_id": slot_id,
                    "status": "skipped",
                    "reason": "insufficient_feedback",
                    "feedback_count": analysis["related_feedback"],
                    "threshold": analysis["threshold"],
                })
                continue
            active = self.registry.active_record(slot_id)
            related = self.feedback.related_records(spec)
            proposals = proposer_obj.propose(
                spec, active["content"], related,
                context={
                    "active_version": active["version_id"],
                    "feedback_count": len(related),
                    "registry": self.registry,
                },
            )
            if not proposals:
                results.append({
                    "slot_id": slot_id,
                    "status": "skipped",
                    "reason": "no_proposal",
                    "feedback_count": len(related),
                })
                continue
            for proposal in list(proposals)[:max_candidates]:
                if isinstance(proposal, dict):
                    content = proposal.get("content")
                    rationale = str(proposal.get("rationale", ""))
                    evidence = list(proposal.get("evidence") or [])
                else:
                    content = proposal
                    rationale, evidence = "", []
                cand = self.create_candidate(
                    slot_id, content, rationale=rationale, evidence=evidence,
                    actor="SA-05",
                )
                if cand["status"] == "rejected":
                    results.append({
                        "slot_id": slot_id,
                        "status": "guard_rejected",
                        "reason": cand["guard"].get("reason", ""),
                        "candidate_id": cand["candidate_id"],
                        "candidate": cand,
                    })
                    continue
                candidate_id = cand["candidate_id"]
                eval_result = self.evaluate_candidate(candidate_id)
                updated = self.get_candidate(candidate_id)
                promotion = None
                if eval_result["passed"] and self.auto_promote and spec.risk_class == "A":
                    delta = self.guard.candidate_delta(slot_id, updated["proposed_content"])
                    token = self._find_evolution_token(slot_id, candidate_id, delta)
                    if token is not None:
                        promotion = self.promote(candidate_id, token=token)
                results.append({
                    "slot_id": slot_id,
                    "status": updated["status"],
                    "candidate_id": candidate_id,
                    "passed": eval_result["passed"],
                    "eval": eval_result,
                    "candidate": self.get_candidate(candidate_id),
                    "promotion": promotion,
                })
        return results

    # ------------------------------------------------------------------ 转正
    def _find_evolution_token(self, slot_id: str, candidate_id: str, delta: float):
        if self.approvals is None:
            return None
        now = self._now()
        fallback = None
        for token in self.approvals.all_tokens():
            ok, _ = validate_evolution_token(
                token, slot_id=slot_id, candidate_id=candidate_id,
                delta=delta, now_ms=now,
            )
            if not ok:
                continue
            if getattr(token, "subject", "") != self.registry.slot(slot_id).kind:
                continue
            if token.candidate_id == candidate_id:
                return token
            if not token.candidate_id and fallback is None:
                fallback = token
        return fallback

    def _queue_upsert(self, entry: dict) -> None:
        cid = entry.get("candidate_id")
        for idx, existing in enumerate(self.manual_queue):
            if existing.get("candidate_id") == cid:
                self.manual_queue[idx] = copy.deepcopy(entry)
                return
        self.manual_queue.append(copy.deepcopy(entry))

    def _queue_remove(self, candidate_id: str) -> None:
        self.manual_queue = [
            e for e in self.manual_queue if e.get("candidate_id") != candidate_id
        ]

    def promote(
        self,
        candidate_id: str,
        *,
        token=None,
        approvers: list[str] | tuple[str, ...] | None = None,
    ) -> dict:
        cand = self.candidates.get(candidate_id)
        if cand is None:
            raise KeyError(f"未知进化候选: {candidate_id}")
        spec = self.registry.slot(cand.slot_id) if self.registry.has_slot(cand.slot_id) else None
        risk_class = spec.risk_class if spec is not None else cand.risk_class
        base_result = {
            "candidate_id": candidate_id,
            "slot_id": cand.slot_id,
            "risk_class": risk_class,
        }
        if cand.status == "rejected" or spec is None:
            return {
                **base_result,
                "decision": "rejected",
                "status": cand.status,
                "reason": "guard_rejected",
                "detail": cand.guard.get("reason", ""),
            }
        if cand.status == "promoted":
            return {
                **base_result,
                "decision": "promoted",
                "status": "promoted",
                "reason": "already_promoted",
                **copy.deepcopy(cand.promotion),
            }
        report = cand.eval_report or {}
        if not report:
            return {
                **base_result,
                "decision": "rejected",
                "status": cand.status,
                "reason": "evaluation_required",
                "detail": "候选尚未完成影子评估",
            }
        if not report.get("passed") or cand.status not in ("shadow_passed", "queued"):
            return {
                **base_result,
                "decision": "rejected",
                "status": cand.status,
                "reason": "eval_not_passed",
                "detail": report.get("annotation", ""),
            }
        now = self._now()
        delta = self.guard.candidate_delta(cand.slot_id, cand.proposed_content)
        token_obj = None
        detail = ""
        if token is None:
            token_obj = self._find_evolution_token(cand.slot_id, candidate_id, delta)
            if token_obj is None:
                detail = "missing_token"
        elif isinstance(token, str):
            token_obj = self.approvals.get(token) if self.approvals is not None else None
            if token_obj is None:
                detail = f"unknown_token:{token}"
        else:
            token_obj = token
        approval: dict[str, Any] | None = None
        if token is not None:
            if token_obj is None:
                if not detail:
                    detail = "unknown_token"
            else:
                ok, reason = self.guard.validate_token(
                    token_obj, slot_id=cand.slot_id, candidate_id=candidate_id,
                    delta=delta, now_ms=now,
                )
                if ok and getattr(token_obj, "subject", "") != spec.kind:
                    ok = False
                    reason = f"subject_mismatch:{getattr(token_obj, 'subject', '')}!={spec.kind}"
                if ok:
                    approval = {
                        "token_id": token_obj.token_id,
                        "approvers": sorted(token_obj.signers),
                        "subject": spec.kind,
                        "mode": "evolution_token",
                        "max_delta": float(token_obj.max_delta.get(cand.slot_id, 0.0)),
                    }
                else:
                    detail = reason
        elif token_obj is not None:
            ok, reason = self.guard.validate_token(
                token_obj, slot_id=cand.slot_id, candidate_id=candidate_id,
                delta=delta, now_ms=now,
            )
            if ok and getattr(token_obj, "subject", "") != spec.kind:
                ok = False
                reason = f"subject_mismatch:{getattr(token_obj, 'subject', '')}!={spec.kind}"
            if ok:
                approval = {
                    "token_id": token_obj.token_id,
                    "approvers": sorted(token_obj.signers),
                    "subject": spec.kind,
                    "mode": "evolution_token",
                    "max_delta": float(token_obj.max_delta.get(cand.slot_id, 0.0)),
                }
            else:
                detail = reason

        if approval is None and token is None and approvers:
            approver_set = set(approvers)
            if EVOLUTION_SIGNERS.issubset(approver_set):
                approval = {
                    "token_id": "",
                    "approvers": sorted(approver_set),
                    "subject": spec.kind,
                    "mode": "manual_dual_sign",
                }
            else:
                missing = sorted(EVOLUTION_SIGNERS - approver_set)
                detail = f"missing_signers:{missing}"

        if approval is None:
            entry = {
                "candidate_id": candidate_id,
                "slot_id": cand.slot_id,
                "risk_class": risk_class,
                "candidate_version": cand.candidate_version,
                "base_version": cand.base_version,
                "delta": delta,
                "reason": detail or "auth_required",
                "required": "dual_sign" if risk_class == "B" else "evolution_token",
                "queued_at_ms": now,
                "status": "pending",
            }
            cand.status = "queued"
            cand.promotion = {
                "decision": "manual_queue",
                "reason": detail or "auth_required",
                "at_ms": now,
            }
            self._emit_candidate(cand)
            self._queue_upsert(entry)
            self.store.append_event("manual_queue.add", {"entry": entry})
            self._audit(
                "SA-08", "evolution.manual_queue",
                {
                    "candidate_id": candidate_id,
                    "slot_id": cand.slot_id,
                    "risk_class": risk_class,
                    "reason": detail or "auth_required",
                    "queue": "auth_required:evolution_manual_queue",
                },
            )
            self._persist()
            return {
                **base_result,
                "decision": "manual_queue",
                "status": "queued",
                "queue": "auth_required:evolution_manual_queue",
                "reason": "auth_required",
                "detail": detail or "auth_required",
                "queue_entry": entry,
            }

        from_version = self.registry.active_version(cand.slot_id)
        self.registry.mark_gray(
            cand.candidate_version, writer="SA-08",
            reason="evolution_promote", approval=approval,
        )
        self._audit(
            "SA-08", "evolution.mark_gray",
            {
                "candidate_id": candidate_id,
                "slot_id": cand.slot_id,
                "version_id": cand.candidate_version,
                "risk_class": risk_class,
                "mode": approval.get("mode"),
            },
        )
        self.registry.activate(
            cand.candidate_version, writer="SA-08",
            reason="evolution_promote", approval=approval,
        )
        candidate_version = cand.candidate_version
        from_candidate = self.candidates.get(from_version)
        if from_candidate is not None and from_candidate.status == "promoted":
            from_candidate.status = "retired"
            self._emit_candidate(from_candidate)
        if candidate_id in [e.get("candidate_id") for e in self.manual_queue]:
            self._queue_remove(candidate_id)
            self.store.append_event("manual_queue.remove", {"candidate_id": candidate_id})
        promotion = {
            "decision": "promoted",
            "from_version": from_version,
            "to_version": candidate_version,
            "token_id": approval.get("token_id", ""),
            "approvers": list(approval.get("approvers", [])),
            "subject": spec.kind,
            "mode": approval.get("mode", ""),
            "at_ms": now,
        }
        cand.status = "promoted"
        cand.promotion = copy.deepcopy(promotion)
        self._emit_candidate(cand)
        self._audit(
            "SA-08", "evolution.promoted",
            {
                "candidate_id": candidate_id,
                "slot_id": cand.slot_id,
                "risk_class": risk_class,
                **promotion,
            },
        )
        self._persist()
        return {
            **base_result,
            "status": "promoted",
            "reason": "approved",
            **promotion,
        }

    # ------------------------------------------------------------------ 回滚
    def _sync_candidates_after_rollback(
        self, changes: list[dict], *, reason: str = "",
    ) -> None:
        now = self._now()
        for change in changes:
            from_id = change.get("from_version", "")
            to_id = change.get("to_version", "")
            from_cand = self.candidates.get(from_id)
            if from_cand is not None and from_cand.status == "promoted":
                from_cand.status = "rolled_back"
                from_cand.promotion = {
                    **copy.deepcopy(from_cand.promotion),
                    "rolled_back_at_ms": now,
                    "rollback_reason": reason,
                }
                self._emit_candidate(from_cand)
            to_cand = self.candidates.get(to_id)
            if to_cand is not None and to_cand.status == "rolled_back":
                to_cand.status = "promoted"
                to_cand.promotion = {
                    **copy.deepcopy(to_cand.promotion),
                    "restored_at_ms": now,
                }
                self._emit_candidate(to_cand)

    def rollback(
        self,
        slot_id: str | None = None,
        *,
        to_version: str | None = None,
        approver: str = "SA-08",
        reason: str = "",
    ) -> dict:
        changes: list[dict] = []
        if slot_id is None:
            if to_version is not None:
                raise ValueError("指定 to_version 时必须同时提供 slot_id")
            for sid in self.registry.slot_ids():
                try:
                    prev = self.registry.previous_active_version(sid)
                except KeyError:
                    prev = None
                if prev is None:
                    continue
                try:
                    change = self.registry.rollback(
                        prev, writer="SA-08", reason=reason,
                        approval={"approver": approver, "reason": reason},
                    )
                except (KeyError, ValueError):
                    continue
                changes.append(change)
        else:
            if not self.registry.has_slot(slot_id):
                raise KeyError(f"未知进化槽位: {slot_id}")
            target = to_version if to_version is not None else self.registry.previous_active_version(slot_id)
            if target is None:
                raise ValueError(f"槽位 {slot_id} 没有可回滚的历史版本")
            change = self.registry.rollback(
                target, writer="SA-08", reason=reason,
                approval={"approver": approver, "reason": reason},
            )
            changes.append(change)

        if not changes:
            return {
                "decision": "noop",
                "rolled_back": [],
                "reason": reason,
                "approver": approver,
            }
        self._sync_candidates_after_rollback(changes, reason=reason)
        self._audit(
            "SA-08", "evolution.rollback",
            {
                "slot_id": slot_id or "*",
                "changes": changes,
                "rolled_back": changes,
                "reason": reason,
                "approver": approver,
            },
        )
        self._persist()
        return {
            "decision": "rolled_back",
            "rolled_back": changes,
            "reason": reason,
            "approver": approver,
        }

    @staticmethod
    def _number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    def guard_after_activate(
        self,
        metrics: dict[str, Any] | None = None,
        *,
        slot_id: str | None = None,
        reason: str = "",
    ) -> dict:
        metrics = metrics or {}
        triggers: list[str] = []

        def add(trigger: str) -> None:
            if trigger and trigger not in triggers:
                triggers.append(trigger)

        if metrics.get("contract_violation"):
            add("contract_violation")
        if metrics.get("gate_regression"):
            add("gate_regression")
        if metrics.get("guardian_frozen") or metrics.get("frozen"):
            add("guardian_frozen")
        if str(metrics.get("drift_severity", "")) == "high":
            add("high_severity_drift")
        drop = metrics.get("primary_metric_drop")
        if self._number(drop) and float(drop) > 0.02:
            add("primary_metric_drop")
        degraded = metrics.get("degraded_rate_increase")
        if self._number(degraded) and float(degraded) > 0.0:
            add("degraded_rate_increased")
        budget_inc = metrics.get("budget_exceeded_rate_increase")
        if self._number(budget_inc) and float(budget_inc) > 0.0:
            add("budget_exceeded_rate_increased")
        if reason:
            add(reason)

        if not triggers:
            return {
                "decision": "kept",
                "triggers": [],
                "rolled_back": [],
                "reason": "",
                "slot_id": slot_id,
                "approver": "SA-08",
            }
        rb_reason = "auto_rollback:" + ",".join(triggers)
        try:
            res = self.rollback(slot_id, reason=rb_reason, approver="SA-08")
        except (KeyError, ValueError) as exc:
            return {
                "decision": "kept",
                "triggers": triggers,
                "rolled_back": [],
                "reason": f"rollback_unavailable:{exc}",
                "slot_id": slot_id,
                "approver": "SA-08",
            }
        if res.get("decision") == "rolled_back":
            self._audit(
                "SA-08", "evolution.auto_rollback",
                {
                    "triggers": triggers,
                    "rolled_back": res.get("rolled_back", []),
                    "reason": rb_reason,
                    "slot_id": slot_id or "*",
                    "approver": "SA-08",
                },
            )
            self._persist()
        return {
            "decision": res.get("decision", "noop"),
            "triggers": triggers,
            "rolled_back": res.get("rolled_back", []),
            "reason": rb_reason if res.get("decision") == "rolled_back" else res.get("reason", ""),
            "slot_id": slot_id,
            "approver": "SA-08",
        }

    def sync_model_bundle_rollback(self, bundle: dict[str, Any] | None) -> dict:
        """模型 bundle 回滚时，按 bundle 记录的集合版本联动回滚提示词/策略。"""
        result: dict[str, list[dict]] = {"prompt": [], "policy": []}
        if not isinstance(bundle, dict):
            return result
        mapping = [
            ("prompt", str(bundle.get("prompt_set_version") or "")),
            ("policy", str(bundle.get("policy_set_version") or "")),
        ]
        for kind, set_version in mapping:
            if not set_version:
                continue
            try:
                changes = self.registry.rollback_to_set(
                    kind, set_version, writer="SA-08",
                    reason="model_bundle_linked_rollback",
                )
            except KeyError as exc:
                self._audit(
                    "SA-08", "evolution.rollback_failed",
                    {
                        "kind": kind,
                        "set_version": set_version,
                        "reason": "unknown_set_version",
                        "error": str(exc),
                    },
                )
                continue
            if changes:
                result[kind] = changes
                self._sync_candidates_after_rollback(
                    changes, reason="model_bundle_linked_rollback",
                )
                self._audit(
                    "SA-08", "evolution.rollback",
                    {
                        "slot_id": "*",
                        "kind": kind,
                        "set_version": set_version,
                        "changes": changes,
                        "rolled_back": changes,
                        "reason": "model_bundle_linked_rollback",
                        "approver": "SA-08",
                    },
                )
        if result["prompt"] or result["policy"]:
            self._persist()
        return result

    # ------------------------------------------------------------------ 查询
    def set_offline_budget_override(self, overrides: dict[str, Any] | None) -> None:
        self.offline_budget_overrides = copy.deepcopy(dict(overrides or {}))

    def status(self) -> dict:
        active: dict[str, dict] = {}
        for slot_id in self.registry.slot_ids():
            spec = self.registry.slot(slot_id)
            try:
                rec = self.registry.active_record(slot_id)
                active[slot_id] = {
                    "version_id": rec["version_id"],
                    "content": rec["content"],
                    "risk_class": spec.risk_class,
                    "kind": spec.kind,
                    "agent": spec.agent,
                }
            except KeyError:
                active[slot_id] = {
                    "version_id": "",
                    "content": None,
                    "risk_class": spec.risk_class,
                    "kind": spec.kind,
                    "agent": spec.agent,
                }
        feedback_by_kind: dict[str, int] = {}
        for rec in self.feedback.export_records():
            kind = str(rec.get("kind", ""))
            feedback_by_kind[kind] = feedback_by_kind.get(kind, 0) + 1
        candidates_by_status: dict[str, int] = {}
        for cand in self.candidates.values():
            candidates_by_status[cand.status] = candidates_by_status.get(cand.status, 0) + 1
        spec = OFFLINE_BUDGET_SPECS[OFFLINE_BUDGET_NAME]
        persistence = {
            "enabled": self.store.has_persistence,
            "directory": str(self.store.directory) if self.store.directory is not None else "",
            "tampered": self.tampered or bool(self.store.tampered_reason),
            "tampered_reason": self.store.tampered_reason,
            "events": self.store.event_count(),
            "integrity": self.store.verify_integrity() if not self.tampered else False,
        }
        return {
            "enabled": True,
            "auto_promote": self.auto_promote,
            "auto_trigger": self.auto_trigger,
            "auto_trigger_watermarks": dict(self.auto_trigger_watermarks),
            "persistence": persistence,
            "prompt_set_version": self.registry.current_prompt_set_version(),
            "policy_set_version": self.registry.current_policy_set_version(),
            "active": active,
            "feedback_count": self.feedback.count(),
            "feedback_by_kind": feedback_by_kind,
            "candidates_total": len(self.candidates),
            "candidates_by_status": candidates_by_status,
            "manual_queue": copy.deepcopy(self.manual_queue),
            "slots": [self.registry.slot(sid).to_dict() for sid in self.registry.slot_ids()],
            "offline_budget": {
                "name": spec.name,
                "max_latency_ms": spec.max_latency_ms,
                "max_model_calls": spec.max_model_calls,
                "max_compute_pct": spec.max_compute_pct,
                "count_tools_against_calls": spec.count_tools_against_calls,
                "overrides": copy.deepcopy(self.offline_budget_overrides),
            },
        }

    def history(self) -> dict:
        return {
            "feedback": self.feedback.export_records(),
            "registry": self.registry.records(),
            "candidates": [c.to_dict() for c in self.candidates.values()],
            "candidate_order": list(self.candidate_order),
            "manual_queue": copy.deepcopy(self.manual_queue),
            "events": self.store.events(),
        }
