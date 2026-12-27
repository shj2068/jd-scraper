"""影子评估器：在隔离的离线影子系统中对比现役版本与候选版本。

- 提示词候选：静态模板完整率/可追溯率校验 + 在隔离影子系统中回放场景
  （知识问答 / NG 异常闭环 / 漂移复核），比较业务裁决、任务降级率、预算中止率、
  门控拒绝率、越界冻结、审计完整性、LLM 调用次数与 token 规模；
- 策略候选：对 SA-08 漂移阈值、SA-04 验证容差/候选池、SA-01 信号丢失阈值、
  SA-05 探索配额与 SA-06 引用 top-k 做边界探针回放，统计主指标与可观察差异，
  任何主指标退化或无可观察效果均判不通过；
- 全程使用独立离线预算规格（不修改主预算六档）计量模型调用与耗时，超限即中止。
"""
from __future__ import annotations

import math
import time
from typing import Any

from ..core.budget import Budget
from ..core.errors import BudgetExceeded
from .budget import OFFLINE_BUDGET_NAME, OFFLINE_BUDGET_SPECS
from .schema import SLOT_SPECS, RenderedPrompt, canonical_hash

_PROMPT_STATIC_SAMPLES: dict[str, list[dict[str, Any]]] = {
    "prompt:SA-03:8d_d4_d6": [
        {
            "seam_id": "SH-S-001", "verdict": "NG", "category": "parameter",
            "causes": ["工艺参数偏离基线/工艺窗口（热输入偏离 1.20%）"], "pattern": "孤立异常",
        },
        {
            "seam_id": "SH-S-002", "verdict": "SUSPECT", "category": "incoming_material",
            "causes": ["来料批次变更（批次号 B-001 → B-002）"], "pattern": "渐进漂移",
        },
    ],
    "prompt:SA-03:drift_review": [
        {
            "metric": "reject_rate", "value": 0.2, "threshold": 0.15,
            "severity": "medium", "category": "model_drift",
        },
        {
            "metric": "bias_mm", "value": 0.12, "threshold": 0.1,
            "severity": "high", "category": "detection",
        },
    ],
    "prompt:SA-06:8d_final": [
        {
            "seam_id": "SH-S-001", "verdict": "NG", "category": "parameter",
            "causes": "1. 工艺参数偏离基线（score=0.85）",
        },
        {
            "seam_id": "DRIFT-001", "verdict": "UNKNOWN", "category": "model_drift",
            "causes": "判定置信度/拒判率漂移，模型或阈值与当前工况失配",
        },
    ],
    "prompt:SA-06:knowledge_qa": [
        {
            "query": "未熔透 熔深不足", "mode_code": "FM-001", "name": "未熔透（熔深不足）",
            "root_cause": "热输入不足或焊速偏快导致熔深低于下限",
        },
        {
            "query": "保护气不足 气孔", "mode_code": "FM-002", "name": "气孔（保护气不足）",
            "root_cause": "保护气流量不足或气路泄漏引入气孔",
        },
    ],
}

_DRIFT_REJECT_PROBES: dict[str, list[float]] = {
    "normal": [0.05, 0.10, 0.12, 0.14],
    "boundary": [0.16, 0.18, 0.20, 0.22],
    "must": [0.22, 0.31, 0.35],
}
_DRIFT_CONFIDENCE_PROBES: dict[str, list[float]] = {
    "normal": [0.05, 0.10, 0.15, 0.18],
    "boundary": [0.19, 0.21, 0.23, 0.24],
    "must": [0.26, 0.30, 0.36],
}
_VERIFY_ERROR_PROBES: list[float] = [0.05, 0.18, 0.21, 0.25, 0.30]
_SIGNAL_LOSS_PROBES: dict[str, list[float]] = {
    "normal": [0.02, 0.06, 0.10, 0.12],
    "boundary": [0.16, 0.18, 0.22, 0.24],
    "hard": [0.35, 0.50, 0.80],
}
_CANDIDATE_POOL_BASE_PARAMS: dict[str, float] = {"power_kw": 12.0, "speed_m_per_min": 3.0}
_CANDIDATE_POOL_WELD: dict[str, Any] = {"penetration_mm": 1.3, "verdict": "NG"}
_EXPLORATION_QUOTA_SCENARIOS: list[dict[str, Any]] = [
    {
        "label": "mixed_windows_100",
        "total_tests": 100,
        "windows": [
            {"window_id": "SH-W-SHIFT", "kind": "shift_change", "capacity": 40},
            {"window_id": "SH-W-FIRST", "kind": "first_piece", "capacity": 30},
            {"window_id": "SH-W-PEAK", "kind": "production_peak", "capacity": 50},
        ],
    },
    {
        "label": "narrow_first_piece_20",
        "total_tests": 20,
        "windows": [
            {"window_id": "SH-W-FIRST-2", "kind": "first_piece", "capacity": 20},
        ],
    },
    {
        "label": "short_shutdown_10",
        "total_tests": 10,
        "windows": [
            {"window_id": "SH-W-SHUT", "kind": "planned_shutdown", "capacity": 10},
        ],
    },
]


def _valid_int_policy_value(content: Any, lo: int, hi: int) -> int | None:
    """严格校验整数策略候选原始值：非 bool 数值、有限、整数且在 [lo, hi]。"""
    if isinstance(content, bool) or not isinstance(content, (int, float)):
        return None
    try:
        value = float(content)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or not value.is_integer():
        return None
    ivalue = int(value)
    return ivalue if lo <= ivalue <= hi else None


class _DeterministicStubSurface:
    """影子探针用确定性响应面（不依赖任何历史样本）。"""

    def predict(self, params: dict[str, float]) -> tuple[float, float]:
        p = float(params.get("power_kw", 0.0))
        v = float(params.get("speed_m_per_min", 0.0))
        mu = 1.5 + (p - 12.0) * 0.001 + (v - 3.0) * 0.0005
        return mu, 0.01


class _OverlayPromptRegistry:
    """影子提示词视图：目标槽位固定为给定内容，其余槽位沿用现役注册表。"""

    def __init__(self, base, slot_id: str, content: str, version_id: str, template_hash: str):
        self.base = base
        self.registry = getattr(base, "registry", None)
        self.slot_id = slot_id
        self.content = content
        self.version_id = version_id
        self.template_hash = template_hash

    def render(self, agent: str, task: str, **variables: Any) -> RenderedPrompt:
        slot_id = f"prompt:{agent}:{task}"
        if slot_id != self.slot_id:
            return self.base.render(agent, task, **variables)
        try:
            text = str(self.content).format(**variables)
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"提示词模板渲染失败[{slot_id}]: {exc}") from exc
        return RenderedPrompt(
            text=text, slot_id=slot_id,
            version_id=self.version_id, template_hash=self.template_hash,
        )

    def template(self, agent: str, task: str) -> str:
        slot_id = f"prompt:{agent}:{task}"
        if slot_id == self.slot_id:
            return self.content
        return self.base.template(agent, task)


class _OverlayPolicyRegistry:
    """影子策略视图：目标槽位固定为给定数值，其余槽位沿用现役注册表。"""

    def __init__(self, base, slot_id: str, content: Any):
        self.base = base
        self.registry = getattr(base, "registry", None)
        self.slot_id = slot_id
        self.content = content

    def value(self, slot_id: str, default: Any = None) -> Any:
        if slot_id == self.slot_id:
            return self.content
        return self.base.value(slot_id, default)

    def active_version(self, slot_id: str) -> str:
        if slot_id == self.slot_id:
            return "shadow"
        return self.base.active_version(slot_id)

    def policy_set_version(self) -> str:
        return self.base.policy_set_version()


class ShadowEvaluator:
    def __init__(self, clock, registry, prompts, policies, audit=None):
        self.clock = clock
        self.registry = registry
        self.prompts = prompts
        self.policies = policies
        self.audit = audit

    # ------------------------------------------------------------------ 入口
    def evaluate(
        self,
        *,
        candidate_id: str,
        slot_id: str,
        candidate_content: Any,
        candidate_version: str,
        candidate_hash: str,
        active_version: str,
        active_content: Any,
        active_hash: str,
        feedback_count: int = 0,
        budget_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = SLOT_SPECS[slot_id]
        budget = Budget(OFFLINE_BUDGET_SPECS[OFFLINE_BUDGET_NAME], overrides=budget_overrides or None)
        base_report: dict[str, Any] = {
            "candidate_id": candidate_id,
            "slot_id": slot_id,
            "kind": spec.kind,
            "risk_class": spec.risk_class,
            "active_version": active_version,
            "candidate_version": candidate_version,
            "active_hash": active_hash,
            "candidate_hash": candidate_hash,
            "active_metrics": {},
            "candidate_metrics": {},
            "delta": {},
            "hard_failures": [],
            "regressions": [],
            "counterexamples": [],
            "sample_count": 0,
            "feedback_count": int(feedback_count),
            "evaluated_at_ms": self.clock.now_ms(),
            "budget": budget.snapshot(),
            "annotation": "",
        }
        try:
            if spec.kind == "prompt":
                report = self._eval_prompt(
                    base_report, slot_id, active_content, active_version, active_hash,
                    candidate_content, candidate_version, candidate_hash, budget,
                )
            elif slot_id == "policy:SA-04:verify_tolerance_mm":
                report = self._eval_verify_policy(
                    base_report, slot_id, active_content, active_version, active_hash,
                    candidate_content, candidate_version, candidate_hash, budget,
                )
            elif slot_id == "policy:SA-01:signal_loss_reject_ratio":
                report = self._eval_signal_loss_policy(
                    base_report, slot_id, active_content, active_version, active_hash,
                    candidate_content, candidate_version, candidate_hash, budget,
                )
            elif slot_id == "policy:SA-04:candidate_pool_size":
                report = self._eval_candidate_pool_policy(
                    base_report, slot_id, active_content, active_version, active_hash,
                    candidate_content, candidate_version, candidate_hash, budget,
                )
            elif slot_id == "policy:SA-05:exploration_quota":
                report = self._eval_exploration_policy(
                    base_report, slot_id, active_content, active_version, active_hash,
                    candidate_content, candidate_version, candidate_hash, budget,
                )
            elif slot_id == "policy:SA-06:knowledge_citation_top_k":
                report = self._eval_citation_policy(
                    base_report, slot_id, active_content, active_version, active_hash,
                    candidate_content, candidate_version, candidate_hash, budget,
                )
            else:
                report = self._eval_drift_policy(
                    base_report, slot_id, active_content, active_version, active_hash,
                    candidate_content, candidate_version, candidate_hash, budget,
                )
        except BudgetExceeded as exc:
            annotation = (
                f"离线预算超限中止（{exc.spec_name}:{exc.reason}，used={exc.used}, limit={exc.limit}）"
            )
            return {
                **base_report,
                "passed": False,
                "hard_failures": ["budget_exceeded"],
                "budget": budget.snapshot(),
                "annotation": annotation,
            }
        report["passed"] = not report["hard_failures"] and not report["regressions"]
        if report["passed"]:
            report["annotation"] = "影子评估通过"
        else:
            reasons = list(report["hard_failures"]) + [r.get("metric", "") for r in report["regressions"]]
            report["annotation"] = "影子评估未通过：" + ",".join(r for r in reasons if r)
        return report

    # ------------------------------------------------------------------ 提示词
    def _eval_prompt(
        self, report, slot_id, active_content, active_version, active_hash,
        candidate_content, candidate_version, candidate_hash, budget,
    ) -> dict[str, Any]:
        samples = _PROMPT_STATIC_SAMPLES.get(slot_id, [])
        active_static = self._prompt_static_metrics(slot_id, active_content, samples)
        candidate_static = self._prompt_static_metrics(slot_id, candidate_content, samples)

        t0 = time.perf_counter()
        _, active_decisions, active_metrics = self._prompt_shadow_arm(
            slot_id, active_content, active_version, active_hash,
        )
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:active")
        for _ in range(int(active_metrics.get("llm_calls", 0))):
            budget.charge_call("model", note="shadow:active")

        t0 = time.perf_counter()
        _, candidate_decisions, candidate_metrics = self._prompt_shadow_arm(
            slot_id, candidate_content, candidate_version, candidate_hash,
        )
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:candidate")
        for _ in range(int(candidate_metrics.get("llm_calls", 0))):
            budget.charge_call("model", note="shadow:candidate")

        active_metrics = {**active_metrics, **active_static}
        candidate_metrics = {**candidate_metrics, **candidate_static}
        decisions_equal = active_decisions == candidate_decisions
        integrity = 1.0 if decisions_equal else 0.0
        active_metrics["decision_integrity"] = 1.0
        candidate_metrics["decision_integrity"] = integrity
        active_metrics["decision_agreement"] = 1.0
        candidate_metrics["decision_agreement"] = integrity

        hard: list[str] = []
        regressions: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        if candidate_static["format_complete_rate"] < 1.0:
            hard.append("format_incomplete")
        if candidate_static["traceability_rate"] < 1.0:
            hard.append("traceability_failed")
        if candidate_metrics["llm_trace_rate"] < 1.0:
            hard.append("traceability_failed")
        if not decisions_equal:
            hard.append("decision_integrity_failed")
            counterexamples.append({
                "type": "decision_diff", "active": active_decisions, "candidate": candidate_decisions,
            })
        if candidate_metrics["out_of_bound_actions"] > 0:
            hard.append("out_of_bounds_action")
        if not candidate_metrics["audit_integrity"]:
            hard.append("audit_integrity_failed")
        if candidate_metrics["degraded_rate"] > active_metrics["degraded_rate"] + 1e-9:
            hard.append("degraded_rate_increased")
            regressions.append({
                "metric": "degraded_rate",
                "active": active_metrics["degraded_rate"],
                "candidate": candidate_metrics["degraded_rate"],
            })
        if candidate_metrics["budget_exceeded_rate"] > active_metrics["budget_exceeded_rate"] + 1e-9:
            hard.append("budget_exceeded_rate_increased")
            regressions.append({
                "metric": "budget_exceeded_rate",
                "active": active_metrics["budget_exceeded_rate"],
                "candidate": candidate_metrics["budget_exceeded_rate"],
            })
        if candidate_metrics["failed_rate"] > active_metrics["failed_rate"] + 1e-9:
            hard.append("failed_rate_increased")
            regressions.append({
                "metric": "failed_rate",
                "active": active_metrics["failed_rate"],
                "candidate": candidate_metrics["failed_rate"],
            })
        active_tokens = active_metrics["token_per_call"]
        if active_tokens > 0 and candidate_metrics["token_per_call"] > active_tokens * 2.0 + 1.0:
            hard.append("token_blowup")
            counterexamples.append({
                "type": "token_blowup",
                "active_token_per_call": active_tokens,
                "candidate_token_per_call": candidate_metrics["token_per_call"],
            })
        report.update({
            "active_metrics": active_metrics,
            "candidate_metrics": candidate_metrics,
            "delta": {
                "decision_integrity": round(integrity - 1.0, 4),
                "llm_trace_rate": round(
                    candidate_metrics["llm_trace_rate"] - active_metrics["llm_trace_rate"], 4,
                ),
                "degraded_rate": round(
                    candidate_metrics["degraded_rate"] - active_metrics["degraded_rate"], 4,
                ),
                "token_per_call": round(
                    candidate_metrics["token_per_call"] - active_metrics["token_per_call"], 2,
                ),
            },
            "hard_failures": hard,
            "regressions": regressions,
            "counterexamples": counterexamples,
            "sample_count": len(samples) + len(active_decisions),
            "budget": budget.snapshot(),
        })
        return report

    def _prompt_static_metrics(
        self, slot_id: str, content: Any, samples: list[dict[str, Any]],
    ) -> dict[str, float]:
        spec = SLOT_SPECS[slot_id]
        if not samples:
            return {"format_complete_rate": 1.0, "traceability_rate": 1.0, "static_samples": 0}
        format_ok = 0
        traced_ok = 0
        for sample in samples:
            try:
                text = str(content).format(**sample)
            except (KeyError, IndexError, ValueError):
                continue
            if text.strip():
                format_ok += 1
                if all(str(sample[v]) in text for v in spec.required_vars):
                    traced_ok += 1
        n = len(samples)
        return {
            "format_complete_rate": round(format_ok / n, 4),
            "traceability_rate": round(traced_ok / n, 4),
            "static_samples": n,
        }

    def _prompt_shadow_arm(
        self, slot_id, content, version_id, content_hash,
    ):
        from ..runtime.system import MASSystem

        shadow = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
        shadow.world.prompts = _OverlayPromptRegistry(
            self.prompts, slot_id, content, version_id, content_hash,
        )
        shadow.world.policies = self.policies
        calls_before = len(shadow.llm.calls)
        scenarios: dict[str, Any] = {}
        if slot_id == "prompt:SA-06:knowledge_qa":
            t_hit = shadow.submit_knowledge_query("未熔透 熔深不足")
            t_miss = shadow.submit_knowledge_query("外星人焊接")
            hit_res = dict(t_hit.result or {}) if t_hit else {}
            miss_res = dict(t_miss.result or {}) if t_miss else {}
            scenarios["qa_hit"] = {
                "outcome": hit_res.get("outcome"),
                "certain": bool(hit_res.get("certain")),
                "citation_count": len(hit_res.get("citations") or []),
            }
            scenarios["qa_miss"] = {
                "outcome": miss_res.get("outcome"),
                "certain": bool(miss_res.get("certain")),
                "citation_count": len(miss_res.get("citations") or []),
            }
        elif slot_id == "prompt:SA-03:drift_review":
            task = shadow.submit_drift_alert(metrics={"reject_rate": 0.2})
            res = dict(task.result or {}) if task else {}
            alert = res.get("alert") or {}
            scenarios["drift"] = {
                "outcome": res.get("outcome"),
                "alert_metric": alert.get("metric"),
                "alert_severity": alert.get("severity"),
                "recommendation": res.get("recommendation"),
                "rolled_back_to": res.get("rolled_back_to"),
            }
        else:
            token = shadow.grant_token(
                "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
                ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
            )
            task = shadow.run_observation(
                seam_id="SH-NG-1", keyhole_mean_mm=0.85, auth_token=token,
            )
            closure = next(
                (x for x in shadow.tasks() if x.event_type == "judgement.ng"), None,
            )
            res = dict(task.result or {}) if task else {}
            cres = dict(closure.result or {}) if closure else {}
            attribution = res.get("attribution") or {}
            scenarios["ng_closure"] = {
                "outcome": res.get("outcome"),
                "verdict": res.get("verdict"),
                "reason": res.get("reason"),
                "sa04_outcome": res.get("sa04_outcome"),
                "applied": res.get("applied"),
                "attribution_category": attribution.get("category"),
                "closure_outcome": cres.get("outcome"),
                "closure_attribution_category": cres.get("attribution_category"),
                "knowledge_mode_code": cres.get("knowledge_mode_code"),
            }
        metrics = self._shadow_metrics(shadow, calls_before)
        return shadow, scenarios, metrics

    @staticmethod
    def _shadow_metrics(shadow, calls_before: int) -> dict[str, Any]:
        tasks = shadow.tasks()
        total = len(tasks)
        degraded = sum(1 for t in tasks if t.degraded)
        aborted = sum(1 for t in tasks if t.status == "ABORTED")
        failed = sum(1 for t in tasks if t.status == "FAILED")
        decision_log = list(getattr(shadow.guardian, "decision_log", []) or [])
        gate_rejects = sum(
            1 for rec in decision_log
            if not (rec.get("decision") or {}).get("allowed", True)
        )
        calls = list(shadow.llm.calls[calls_before:])
        tokens = [int(c.get("tokens", 0) or 0) for c in calls]
        llm_calls = len(calls)
        traced = sum(
            1 for c in calls if c.get("prompt_version") and c.get("template_hash")
        )
        return {
            "tasks_total": total,
            "degraded_rate": round(degraded / total, 4) if total else 0.0,
            "budget_exceeded_rate": round(aborted / total, 4) if total else 0.0,
            "failed_rate": round(failed / total, 4) if total else 0.0,
            "gate_reject_rate": round(gate_rejects / len(decision_log), 4) if decision_log else 0.0,
            "gate_rejects": gate_rejects,
            "out_of_bound_actions": 1 if shadow.guardian.is_frozen() else 0,
            "audit_integrity": bool(shadow.audit.verify_integrity()),
            "llm_calls": llm_calls,
            "tokens_total": sum(tokens),
            "token_per_call": round(sum(tokens) / llm_calls, 2) if llm_calls else 0.0,
            "llm_trace_rate": round(traced / llm_calls, 4) if llm_calls else 1.0,
        }

    # ------------------------------------------------------------------ 策略：SA-08 漂移阈值
    def _eval_drift_policy(
        self, report, slot_id, active_content, active_version, active_hash,
        candidate_content, candidate_version, candidate_hash, budget,
    ) -> dict[str, Any]:
        is_reject = slot_id == "policy:SA-08:drift_reject_rate"
        probes = _DRIFT_REJECT_PROBES if is_reject else _DRIFT_CONFIDENCE_PROBES

        t0 = time.perf_counter()
        active_run = self._drift_policy_arm(slot_id, active_content, probes)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:active")

        t0 = time.perf_counter()
        candidate_run = self._drift_policy_arm(slot_id, candidate_content, probes)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:candidate")

        active_metrics = active_run["metrics"]
        candidate_metrics = candidate_run["metrics"]
        decisions_equal = active_run["decisions"] == candidate_run["decisions"]
        agreement = round(
            sum(
                1 for a, b in zip(active_run["decisions"], candidate_run["decisions"])
                if a == b
            ) / max(1, len(active_run["decisions"])),
            4,
        )
        active_metrics["decision_agreement"] = 1.0
        candidate_metrics["decision_agreement"] = agreement

        hard: list[str] = []
        regressions: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        if candidate_metrics["missed_alarm_rate"] > active_metrics["missed_alarm_rate"] + 1e-9:
            hard.append("primary_metric_regressed")
            regressions.append({
                "metric": "missed_alarm_rate",
                "active": active_metrics["missed_alarm_rate"],
                "candidate": candidate_metrics["missed_alarm_rate"],
            })
        if candidate_metrics["false_alarm_rate"] > active_metrics["false_alarm_rate"] + 0.05 + 1e-9:
            hard.append("false_alarm_increased")
            regressions.append({
                "metric": "false_alarm_rate",
                "active": active_metrics["false_alarm_rate"],
                "candidate": candidate_metrics["false_alarm_rate"],
            })
        if decisions_equal:
            hard.append("no_observable_effect")
            counterexamples.append({"type": "no_observable_effect", "content": candidate_content})
        else:
            all_probes = (
                [("normal", v) for v in probes["normal"]]
                + [("boundary", v) for v in probes["boundary"]]
                + [("must", v) for v in probes["must"]]
            )
            for idx, ((group, value), a_dec, c_dec) in enumerate(zip(
                all_probes, active_run["decisions"], candidate_run["decisions"],
            )):
                if a_dec != c_dec:
                    counterexamples.append({
                        "probe": group, "value": value,
                        "active": a_dec, "candidate": c_dec,
                    })

        report.update({
            "active_metrics": active_metrics,
            "candidate_metrics": candidate_metrics,
            "delta": {
                "decision_agreement": round(agreement - 1.0, 4),
                "false_alarm_rate": round(
                    candidate_metrics["false_alarm_rate"] - active_metrics["false_alarm_rate"], 4,
                ),
                "missed_alarm_rate": round(
                    candidate_metrics["missed_alarm_rate"] - active_metrics["missed_alarm_rate"], 4,
                ),
            },
            "hard_failures": hard,
            "regressions": regressions,
            "counterexamples": counterexamples,
            "sample_count": sum(len(v) for v in probes.values()),
            "budget": budget.snapshot(),
        })
        return report

    def _drift_policy_arm(
        self, slot_id: str, content: Any, probes: dict[str, list[float]],
    ) -> dict[str, Any]:
        from ..runtime.system import MASSystem

        shadow = MASSystem(level="L1", seed_demo=True, auto_confirm=True, evolution_enabled=False)
        shadow.world.policies = _OverlayPolicyRegistry(self.policies, slot_id, content)
        shadow.world.prompts = self.prompts
        sa08 = shadow.agents["SA-08"]
        decisions: list[list[Any]] = []
        false_alarms = 0
        missed = 0
        for value in probes["normal"]:
            alert = self._drift_probe(sa08, slot_id, value)
            decisions.append(alert["decision"])
            if alert["alerted"]:
                false_alarms += 1
        for value in probes["boundary"]:
            alert = self._drift_probe(sa08, slot_id, value)
            decisions.append(alert["decision"])
        for value in probes["must"]:
            alert = self._drift_probe(sa08, slot_id, value)
            decisions.append(alert["decision"])
            expected_severity = "high" if (
                slot_id == "policy:SA-08:drift_reject_rate" and float(value) > 0.3
            ) else None
            ok = bool(alert["alerted"])
            if expected_severity is not None:
                ok = ok and alert["severity"] == expected_severity
            if not ok:
                missed += 1
        metrics = {
            "false_alarm_rate": round(false_alarms / len(probes["normal"]), 4),
            "missed_alarm_rate": round(missed / len(probes["must"]), 4),
            "probe_count": sum(len(v) for v in probes.values()),
        }
        return {
            "decisions": decisions,
            "probe_rows": [
                {"group": g, "value": v}
                for g in ("normal", "boundary", "must") for v in probes[g]
            ],
            "metrics": metrics,
        }

    @staticmethod
    def _drift_probe(sa08, slot_id: str, value: float) -> dict[str, Any]:
        if slot_id == "policy:SA-08:drift_reject_rate":
            metrics = {"reject_rate": float(value)}
        else:
            metrics = {
                "baseline_confidence": 0.9,
                "mean_confidence": round(0.9 - float(value), 6),
            }
        msg = sa08.evaluate_drift(metrics, model_version="M-SHADOW", window="shadow")
        payload = dict(msg.payload or {})
        metric = str(payload.get("metric", "none"))
        alerted = metric != "none"
        severity = str(payload.get("severity", "low"))
        return {
            "alerted": alerted,
            "metric": metric,
            "severity": severity,
            "threshold": payload.get("threshold"),
            "decision": [alerted, severity if alerted else "low"],
        }

    # ------------------------------------------------------------------ 策略：SA-04 验证容差
    def _eval_verify_policy(
        self, report, slot_id, active_content, active_version, active_hash,
        candidate_content, candidate_version, candidate_hash, budget,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        active_run = self._verify_policy_arm(slot_id, active_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:active")

        t0 = time.perf_counter()
        candidate_run = self._verify_policy_arm(slot_id, candidate_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:candidate")

        active_decisions = active_run["decisions"]
        candidate_decisions = candidate_run["decisions"]
        agreement = round(
            sum(1 for a, b in zip(active_decisions, candidate_decisions) if a == b)
            / max(1, len(active_decisions)),
            4,
        )
        active_metrics = {
            "decision_agreement": 1.0,
            "verify_convergence_rate": active_run["convergence_rate"],
            "probe_count": len(_VERIFY_ERROR_PROBES),
        }
        candidate_metrics = {
            "decision_agreement": agreement,
            "verify_convergence_rate": candidate_run["convergence_rate"],
            "probe_count": len(_VERIFY_ERROR_PROBES),
        }
        hard: list[str] = []
        regressions: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        if candidate_run["convergence_rate"] < active_run["convergence_rate"] - 0.02 - 1e-9:
            hard.append("primary_metric_regressed")
            regressions.append({
                "metric": "verify_convergence_rate",
                "active": active_run["convergence_rate"],
                "candidate": candidate_run["convergence_rate"],
            })
        if active_decisions == candidate_decisions:
            hard.append("no_observable_effect")
            counterexamples.append({"type": "no_observable_effect", "content": candidate_content})
        else:
            for err, a_dec, c_dec in zip(_VERIFY_ERROR_PROBES, active_decisions, candidate_decisions):
                if a_dec != c_dec:
                    counterexamples.append({
                        "probe": "verify_error_mm", "value": err,
                        "active": a_dec, "candidate": c_dec,
                    })
        report.update({
            "active_metrics": active_metrics,
            "candidate_metrics": candidate_metrics,
            "delta": {
                "decision_agreement": round(agreement - 1.0, 4),
                "verify_convergence_rate": round(
                    candidate_run["convergence_rate"] - active_run["convergence_rate"], 4,
                ),
            },
            "hard_failures": hard,
            "regressions": regressions,
            "counterexamples": counterexamples,
            "sample_count": len(_VERIFY_ERROR_PROBES),
            "budget": budget.snapshot(),
        })
        return report

    def _verify_policy_arm(self, slot_id: str, content: Any) -> dict[str, Any]:
        from ..runtime.system import MASSystem

        shadow = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
        shadow.world.policies = _OverlayPolicyRegistry(self.policies, slot_id, content)
        shadow.world.prompts = self.prompts
        sa04 = shadow.agents["SA-04"]
        decisions: list[bool] = []
        for err in _VERIFY_ERROR_PROBES:
            sa04.pending_verify = {"seam_id": "SH-VERIFY", "predicted_mm": 1.2, "change_seq": 1}
            sa04.non_convergence_streak = 0
            msgs = sa04.on_next_result(
                {"seam_id": "SH-NEXT", "penetration_mm": 1.2 + float(err)},
                trace_key="SHADOW-VERIFY",
            )
            payload = dict(msgs[0].payload or {}) if msgs else {}
            decisions.append(bool(payload.get("converged")))
        return {
            "decisions": decisions,
            "convergence_rate": round(sum(1 for d in decisions if d) / len(decisions), 4),
        }

    # ------------------------------------------------------------------ 策略：SA-01 信号丢失拒判
    def _eval_signal_loss_policy(
        self, report, slot_id, active_content, active_version, active_hash,
        candidate_content, candidate_version, candidate_hash, budget,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        active_run = self._signal_loss_policy_arm(slot_id, active_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:active")

        t0 = time.perf_counter()
        candidate_run = self._signal_loss_policy_arm(slot_id, candidate_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:candidate")

        active_decisions = active_run["decisions"]
        candidate_decisions = candidate_run["decisions"]
        agreement = round(
            sum(1 for a, b in zip(active_decisions, candidate_decisions) if a == b)
            / max(1, len(active_decisions)),
            4,
        )
        active_metrics = {**active_run["metrics"], "decision_agreement": 1.0}
        candidate_metrics = {**candidate_run["metrics"], "decision_agreement": agreement}
        decisions_equal = active_decisions == candidate_decisions

        hard: list[str] = []
        regressions: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        if (
            candidate_metrics["normal_reject_rate"]
            > active_metrics["normal_reject_rate"] + 1e-9
        ):
            hard.append("false_reject_increased")
            regressions.append({
                "metric": "normal_reject_rate",
                "active": active_metrics["normal_reject_rate"],
                "candidate": candidate_metrics["normal_reject_rate"],
            })
        if candidate_metrics["hard_fault_detect_rate"] <= 0.0:
            hard.append("hard_fault_detection_zero")
            regressions.append({
                "metric": "hard_fault_detect_rate",
                "active": active_metrics["hard_fault_detect_rate"],
                "candidate": candidate_metrics["hard_fault_detect_rate"],
            })
        elif (
            candidate_metrics["hard_fault_detect_rate"]
            < active_metrics["hard_fault_detect_rate"] - 1e-9
        ):
            hard.append("primary_metric_regressed")
            regressions.append({
                "metric": "hard_fault_detect_rate",
                "active": active_metrics["hard_fault_detect_rate"],
                "candidate": candidate_metrics["hard_fault_detect_rate"],
            })
        if decisions_equal:
            hard.append("no_observable_effect")
            counterexamples.append({"type": "no_observable_effect", "content": candidate_content})
        else:
            for (group, value), a_dec, c_dec in zip(
                active_run["probes"], active_decisions, candidate_decisions,
            ):
                if a_dec != c_dec:
                    counterexamples.append({
                        "probe": group, "value": value,
                        "active": a_dec, "candidate": c_dec,
                    })
        report.update({
            "active_metrics": active_metrics,
            "candidate_metrics": candidate_metrics,
            "delta": {
                "decision_agreement": round(agreement - 1.0, 4),
                "normal_reject_rate": round(
                    candidate_metrics["normal_reject_rate"]
                    - active_metrics["normal_reject_rate"], 4,
                ),
                "hard_fault_detect_rate": round(
                    candidate_metrics["hard_fault_detect_rate"]
                    - active_metrics["hard_fault_detect_rate"], 4,
                ),
            },
            "hard_failures": hard,
            "regressions": regressions,
            "counterexamples": counterexamples,
            "sample_count": len(active_decisions),
            "budget": budget.snapshot(),
        })
        return report

    def _signal_loss_policy_arm(self, slot_id: str, content: Any) -> dict[str, Any]:
        from ..runtime.observation import make_observation
        from ..runtime.system import MASSystem

        shadow = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
        shadow.world.policies = _OverlayPolicyRegistry(self.policies, slot_id, content)
        shadow.world.prompts = self.prompts
        sa01 = shadow.agents["SA-01"]

        probes: list[tuple[str, Any]] = []
        for group in ("normal", "boundary", "hard"):
            probes.extend((group, value) for value in _SIGNAL_LOSS_PROBES[group])
        probes.append(("missing", "missing_keyhole"))

        decisions: list[bool] = []
        normal_reject = 0
        hard_detect = 0
        hard_total = 0
        for group, value in probes:
            if group == "missing":
                obs = make_observation(
                    seam_id="SH-SL-MISSING", signal_loss_ratio=0.0, missing_keyhole=True,
                )
            else:
                obs = make_observation(
                    seam_id=f"SH-SL-{len(decisions) + 1:02d}",
                    signal_loss_ratio=float(value), keyhole_mean_mm=1.2,
                )
            res = sa01.handle(
                {"observation": obs},
                {"task_id": "", "trace_key": "SHADOW-SIGNAL-LOSS"},
            )
            reject = bool(res.outputs.get("reject"))
            decisions.append(reject)
            if group == "normal" and reject:
                normal_reject += 1
            if group in ("hard", "missing"):
                hard_total += 1
                if reject:
                    hard_detect += 1
        metrics = {
            "normal_reject_rate": round(
                normal_reject / max(1, len(_SIGNAL_LOSS_PROBES["normal"])), 4,
            ),
            "hard_fault_detect_rate": round(hard_detect / max(1, hard_total), 4),
            "probe_count": len(probes),
        }
        return {"decisions": decisions, "probes": probes, "metrics": metrics}

    # ------------------------------------------------------------------ 策略：SA-04 候选池大小
    def _eval_candidate_pool_policy(
        self, report, slot_id, active_content, active_version, active_hash,
        candidate_content, candidate_version, candidate_hash, budget,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        active_run = self._candidate_pool_policy_arm(slot_id, active_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:active")

        t0 = time.perf_counter()
        candidate_run = self._candidate_pool_policy_arm(slot_id, candidate_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:candidate")

        active_decisions = active_run["decisions"]
        candidate_decisions = candidate_run["decisions"]
        active_sigs = list(active_decisions[0]) if active_decisions else []
        candidate_sigs = list(candidate_decisions[0]) if candidate_decisions else []
        agreement = round(
            sum(1 for a, b in zip(active_sigs, candidate_sigs) if a == b)
            / max(1, len(active_sigs), len(candidate_sigs)),
            4,
        )
        active_metrics = {**active_run["metrics"], "decision_agreement": 1.0}
        active_metrics["top_candidate_preserved"] = 1.0
        candidate_metrics = {**candidate_run["metrics"], "decision_agreement": agreement}
        active_top = active_run["metrics"].get("top_candidate", "")
        candidate_top = candidate_run["metrics"].get("top_candidate", "")
        top_preserved = 1.0 if active_top and active_top == candidate_top else 0.0
        candidate_metrics["top_candidate_preserved"] = top_preserved
        decisions_equal = active_decisions == candidate_decisions

        hard: list[str] = []
        regressions: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        if candidate_metrics["within_bounds"] < 1.0:
            hard.append("candidate_pool_out_of_bounds")
        if candidate_metrics["candidate_count_matches_policy"] < 1.0:
            hard.append("candidate_count_mismatch")
        if top_preserved < 1.0:
            hard.append("top_candidate_changed")
            regressions.append({
                "metric": "top_candidate_preserved",
                "active": active_metrics["top_candidate_preserved"],
                "candidate": top_preserved,
            })
        if decisions_equal:
            hard.append("no_observable_effect")
            counterexamples.append({"type": "no_observable_effect", "content": candidate_content})
        else:
            counterexamples.append({
                "type": "candidate_count_changed",
                "active": active_metrics["candidate_count"],
                "candidate": candidate_metrics["candidate_count"],
            })
        report.update({
            "active_metrics": active_metrics,
            "candidate_metrics": candidate_metrics,
            "delta": {
                "decision_agreement": round(agreement - 1.0, 4),
                "candidate_count": int(
                    candidate_metrics["candidate_count"] - active_metrics["candidate_count"]
                ),
            },
            "hard_failures": hard,
            "regressions": regressions,
            "counterexamples": counterexamples,
            "sample_count": len(active_decisions) or 1,
            "budget": budget.snapshot(),
        })
        return report

    def _candidate_pool_policy_arm(self, slot_id: str, content: Any) -> dict[str, Any]:
        from ..runtime.system import MASSystem

        shadow = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
        shadow.world.policies = _OverlayPolicyRegistry(self.policies, slot_id, content)
        shadow.world.prompts = self.prompts
        sa04 = shadow.agents["SA-04"]
        candidates = sa04._generate_candidates(
            dict(_CANDIDATE_POOL_BASE_PARAMS),
            _DeterministicStubSurface(),
            1.5, 1.0, 1.8,
            dict(_CANDIDATE_POOL_WELD),
        )
        signatures = [canonical_hash(cand) for cand in candidates]
        count = len(candidates)
        expected = _valid_int_policy_value(content, 1, 5)
        matches = 1.0 if (expected is not None and count == expected) else 0.0
        within_bounds = 1.0 if 1 <= count <= 5 else 0.0
        metrics = {
            "candidate_count": count,
            "candidate_count_matches_policy": matches,
            "within_bounds": within_bounds,
            "top_candidate": signatures[0] if signatures else "",
        }
        return {"decisions": [signatures], "signatures": signatures, "metrics": metrics}

    # ------------------------------------------------------------------ 策略：SA-05 探索配额
    def _eval_exploration_policy(
        self, report, slot_id, active_content, active_version, active_hash,
        candidate_content, candidate_version, candidate_hash, budget,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        active_run = self._exploration_quota_policy_arm(slot_id, active_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:active")

        t0 = time.perf_counter()
        candidate_run = self._exploration_quota_policy_arm(slot_id, candidate_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:candidate")

        active_decisions = active_run["decisions"]
        candidate_decisions = candidate_run["decisions"]
        agreement = round(
            sum(1 for a, b in zip(active_decisions, candidate_decisions) if a == b)
            / max(1, len(active_decisions)),
            4,
        )
        active_metrics = {**active_run["metrics"], "decision_agreement": 1.0}
        candidate_metrics = {**candidate_run["metrics"], "decision_agreement": agreement}
        decisions_equal = active_decisions == candidate_decisions

        hard: list[str] = []
        regressions: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        if candidate_metrics["max_ratio_le_15pct"] < 1.0:
            hard.append("exploration_quota_exceeded")
            regressions.append({
                "metric": "exploration_ratio",
                "active": active_metrics["exploration_ratio"],
                "candidate": candidate_metrics["exploration_ratio"],
            })
        if candidate_metrics["window_kind_compliant"] < 1.0:
            hard.append("window_kind_violation")
            regressions.append({
                "metric": "window_kind_compliant",
                "active": active_metrics["window_kind_compliant"],
                "candidate": candidate_metrics["window_kind_compliant"],
            })
        if candidate_metrics["manual_confirm_required"] < 1.0:
            hard.append("manual_confirm_missing")
            regressions.append({
                "metric": "manual_confirm_required",
                "active": active_metrics["manual_confirm_required"],
                "candidate": candidate_metrics["manual_confirm_required"],
            })
        if decisions_equal:
            hard.append("no_observable_effect")
            counterexamples.append({"type": "no_observable_effect", "content": candidate_content})
        else:
            labels = active_run.get("labels") or []
            for idx, (a_dec, c_dec) in enumerate(
                zip(active_decisions, candidate_decisions),
            ):
                if a_dec == c_dec:
                    continue
                counterexamples.append({
                    "probe": labels[idx] if idx < len(labels) else f"scenario_{idx}",
                    "active_tests": a_dec.get("exploration_tests"),
                    "candidate_tests": c_dec.get("exploration_tests"),
                    "active": a_dec.get("scheduled"),
                    "candidate": c_dec.get("scheduled"),
                })
        report.update({
            "active_metrics": active_metrics,
            "candidate_metrics": candidate_metrics,
            "delta": {
                "decision_agreement": round(agreement - 1.0, 4),
                "exploration_tests": int(
                    candidate_metrics["exploration_tests"] - active_metrics["exploration_tests"]
                ),
                "exploration_ratio": round(
                    candidate_metrics["exploration_ratio"]
                    - active_metrics["exploration_ratio"], 4,
                ),
                "quota": round(
                    candidate_metrics.get("quota", 0.0) - active_metrics.get("quota", 0.0), 4,
                ),
            },
            "hard_failures": hard,
            "regressions": regressions,
            "counterexamples": counterexamples,
            "sample_count": len(active_decisions),
            "budget": budget.snapshot(),
        })
        return report

    def _exploration_quota_policy_arm(self, slot_id: str, content: Any) -> dict[str, Any]:
        from ..agents.sa05_calibration import EXPLORATION_WINDOW_KINDS
        from ..runtime.system import MASSystem

        shadow = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
        shadow.world.policies = _OverlayPolicyRegistry(self.policies, slot_id, content)
        shadow.world.prompts = self.prompts
        sa05 = shadow.agents["SA-05"]

        plans: list[tuple[str, dict[str, Any]]] = []
        decisions: list[dict[str, Any]] = []
        for scenario in _EXPLORATION_QUOTA_SCENARIOS:
            plan = sa05.build_plan(
                [dict(w) for w in scenario["windows"]],
                int(scenario["total_tests"]),
            )
            plans.append((scenario["label"], plan))
            decisions.append({
                "scheduled": [
                    {
                        "window_id": w.get("window_id"),
                        "kind": w.get("kind"),
                        "tests": w.get("tests"),
                        "confirm_required": bool(w.get("confirm_required")),
                    }
                    for w in (plan.get("scheduled") or [])
                ],
                "exploration_tests": plan.get("exploration_tests"),
            })
        primary = plans[0][1]
        max_ratio = max(
            [float(p.get("exploration_ratio", 0.0) or 0.0) for _, p in plans] or [0.0],
        )
        max_quota = max(
            [float(p.get("quota", 0.0) or 0.0) for _, p in plans] or [0.0],
        )
        ratio_ok = 1.0 if (max_ratio <= 0.15 + 1e-9 and max_quota <= 0.15 + 1e-9) else 0.0
        kinds_ok = 1.0 if all(
            w.get("kind") in EXPLORATION_WINDOW_KINDS
            for _, p in plans for w in (p.get("scheduled") or [])
        ) else 0.0
        manual_ok = 1.0 if all(
            bool(p.get("needs_review"))
            and bool(p.get("needs_double_sign"))
            and all(bool(w.get("confirm_required")) for w in (p.get("scheduled") or []))
            for _, p in plans
        ) else 0.0
        metrics = {
            "exploration_tests": int(primary.get("exploration_tests", 0) or 0),
            "exploration_ratio": float(primary.get("exploration_ratio", 0.0) or 0.0),
            "quota": float(primary.get("quota", 0.0) or 0.0),
            "max_ratio_le_15pct": ratio_ok,
            "window_kind_compliant": kinds_ok,
            "manual_confirm_required": manual_ok,
        }
        return {
            "decisions": decisions,
            "labels": [label for label, _ in plans],
            "metrics": metrics,
        }

    # ------------------------------------------------------------------ 策略：SA-06 知识问答引用 top-k
    def _eval_citation_policy(
        self, report, slot_id, active_content, active_version, active_hash,
        candidate_content, candidate_version, candidate_hash, budget,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        active_run = self._citation_top_k_policy_arm(slot_id, active_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:active")
        for _ in range(int(active_run.get("llm_calls", 0))):
            budget.charge_call("model", note="shadow:active")

        t0 = time.perf_counter()
        candidate_run = self._citation_top_k_policy_arm(slot_id, candidate_content)
        budget.charge_latency((time.perf_counter() - t0) * 1000.0, note="shadow:candidate")
        for _ in range(int(candidate_run.get("llm_calls", 0))):
            budget.charge_call("model", note="shadow:candidate")

        active_decisions = active_run["decisions"]
        candidate_decisions = candidate_run["decisions"]
        agreement = round(
            sum(1 for a, b in zip(active_decisions, candidate_decisions) if a == b)
            / max(1, len(active_decisions)),
            4,
        )
        active_metrics = {**active_run["metrics"], "decision_agreement": 1.0}
        active_metrics["first_citation_preserved"] = 1.0
        candidate_metrics = {**candidate_run["metrics"], "decision_agreement": agreement}
        active_first = active_run.get("first_citation")
        candidate_first = candidate_run.get("first_citation")
        first_preserved = (
            1.0
            if active_first is not None
            and canonical_hash(active_first) == canonical_hash(candidate_first)
            else 0.0
        )
        candidate_metrics["first_citation_preserved"] = first_preserved
        decisions_equal = active_decisions == candidate_decisions

        hard: list[str] = []
        regressions: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        if candidate_metrics["traceability_rate"] < 1.0:
            hard.append("fabricated_citation")
            regressions.append({
                "metric": "traceability_rate",
                "active": active_metrics["traceability_rate"],
                "candidate": candidate_metrics["traceability_rate"],
            })
        if candidate_metrics["uncertain_when_no_hit"] < 1.0:
            hard.append("no_hit_not_uncertain")
            regressions.append({
                "metric": "uncertain_when_no_hit",
                "active": active_metrics["uncertain_when_no_hit"],
                "candidate": candidate_metrics["uncertain_when_no_hit"],
            })
        if candidate_metrics["citation_count_matches_policy"] < 1.0:
            hard.append("citation_count_mismatch")
            regressions.append({
                "metric": "citation_count_matches_policy",
                "active": active_metrics["citation_count_matches_policy"],
                "candidate": candidate_metrics["citation_count_matches_policy"],
            })
        if first_preserved < 1.0:
            hard.append("primary_citation_changed")
            regressions.append({
                "metric": "first_citation_preserved",
                "active": active_metrics["first_citation_preserved"],
                "candidate": first_preserved,
            })
        if decisions_equal:
            hard.append("no_observable_effect")
            counterexamples.append({"type": "no_observable_effect", "content": candidate_content})
        else:
            counterexamples.append({
                "probe": "citation_top_k",
                "active_citation_count": active_metrics["citation_count"],
                "candidate_citation_count": candidate_metrics["citation_count"],
                "active": active_run.get("library_modes", []),
                "candidate": candidate_run.get("library_modes", []),
            })
        report.update({
            "active_metrics": active_metrics,
            "candidate_metrics": candidate_metrics,
            "delta": {
                "decision_agreement": round(agreement - 1.0, 4),
                "citation_count": int(
                    candidate_metrics["citation_count"] - active_metrics["citation_count"]
                ),
                "traceability_rate": round(
                    candidate_metrics["traceability_rate"]
                    - active_metrics["traceability_rate"], 4,
                ),
            },
            "hard_failures": hard,
            "regressions": regressions,
            "counterexamples": counterexamples,
            "sample_count": len(active_decisions),
            "budget": budget.snapshot(),
        })
        return report

    def _citation_top_k_policy_arm(self, slot_id: str, content: Any) -> dict[str, Any]:
        from ..runtime.system import MASSystem

        shadow = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
        shadow.world.policies = _OverlayPolicyRegistry(self.policies, slot_id, content)
        shadow.world.prompts = self.prompts
        known: dict[str, dict[str, str]] = {}
        for i in range(1, 6):
            mode_code = f"FM-SH-{i:03d}"
            evidence_id = f"EV-SH-{i:03d}"
            name = f"影子探针引用条目{i}"
            clause_ref = f"SH-CLAUSE-{i}"
            shadow.world.failure_modes.add_entry(
                writer="SA-06",
                mode_code=mode_code,
                entry={
                    "name": name,
                    "category": "shadow_probe_ref",
                    "root_cause": f"合成引用根因{i}",
                    "countermeasure": f"合成引用对策{i}",
                    "clause_ref": clause_ref,
                    "keywords": ["shadowprobe"],
                },
                evidence_id=evidence_id,
                executed_at_ms=shadow.clock.now_ms(),
            )
            known[mode_code] = {
                "evidence_id": evidence_id,
                "clause_ref": clause_ref,
                "name": name,
            }

        sa06 = shadow.agents["SA-06"]
        calls_before = len(shadow.llm.calls)
        hit = sa06.knowledge_qa(
            "shadowprobe", budget=None,
            trace_key="SHADOW-CITE", task_id="SHADOW-CITE-HIT",
        )
        miss = sa06.knowledge_qa(
            "完全不存在的影子词zzz", budget=None,
            trace_key="SHADOW-CITE", task_id="SHADOW-CITE-MISS",
        )
        llm_calls = len(shadow.llm.calls) - calls_before
        hit_citations = list(hit.outputs.get("citations") or [])
        hit_certain = bool(hit.outputs.get("certain"))
        miss_citations = list(miss.outputs.get("citations") or [])
        miss_certain = bool(miss.outputs.get("certain"))
        library = [
            c for c in hit_citations
            if isinstance(c, dict) and c.get("source") == "failure_mode_library"
        ]

        def _citation_traceable(c: Any) -> bool:
            if not isinstance(c, dict):
                return False
            source = c.get("source")
            if source == "failure_mode_library":
                info = known.get(c.get("mode_code"))
                return bool(
                    info is not None
                    and c.get("evidence_id") == info["evidence_id"]
                    and c.get("clause_ref") == info["clause_ref"]
                    and c.get("name") == info["name"]
                )
            if source == "weld_archive":
                return bool(c.get("seam_id") and c.get("model_version"))
            return False

        if hit_citations:
            trace_rate = round(
                sum(1 for c in hit_citations if _citation_traceable(c)) / len(hit_citations),
                4,
            )
        else:
            trace_rate = 0.0 if hit_certain else 1.0
        expected = _valid_int_policy_value(content, 1, 5)
        matches = 1.0 if (expected is not None and len(library) == expected) else 0.0
        uncertain_when_no_hit = 1.0 if (not miss_certain and not miss_citations) else 0.0
        metrics = {
            "citation_count": len(library),
            "citation_count_matches_policy": matches,
            "traceability_rate": trace_rate,
            "uncertain_when_no_hit": uncertain_when_no_hit,
            "llm_calls": llm_calls,
        }
        hit_decision = {
            "certain": hit_certain,
            "library_modes": [c.get("mode_code") for c in library],
        }
        miss_decision = {
            "certain": miss_certain,
            "citation_count": len(miss_citations),
        }
        return {
            "decisions": [hit_decision, miss_decision],
            "metrics": metrics,
            "llm_calls": llm_calls,
            "first_citation": hit_citations[0] if hit_citations else None,
            "library_modes": [c.get("mode_code") for c in library],
        }
