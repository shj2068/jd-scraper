"""影子评估：提示词隔离回放、策略边界探针、离线预算与报告落盘。"""
from __future__ import annotations

import json

import pytest

from wonsor_mas.evolution import OFFLINE_BUDGET_NAME
from wonsor_mas.runtime.system import MASSystem

QA_SLOT = "prompt:SA-06:knowledge_qa"
QA_VALID = "请依据出处作答 query={query} top={mode_code} {name} root_cause={root_cause}"


def _system(evolution_dir=None) -> MASSystem:
    return MASSystem(
        level="L2", seed_demo=True, auto_confirm=True, evolution_dir=evolution_dir,
    )


def test_prompt_candidate_shadow_evaluation_passes_with_metrics_and_budget():
    s = _system()
    engine = s.evolution
    cand = engine.create_candidate(QA_SLOT, QA_VALID, rationale="r", evidence=["FB-1"])
    cid = cand["candidate_id"]
    out = engine.evaluate_candidate(cid)
    assert out["passed"] is True
    assert out["status"] == "shadow_passed"
    assert out["hard_failures"] == []
    assert out["regressions"] == []
    assert out["annotation"] == "影子评估通过"
    report = out["report"]
    assert report["passed"] is True
    assert report["slot_id"] == QA_SLOT
    assert report["kind"] == "prompt"
    assert report["risk_class"] == "A"
    assert report["candidate_version"] == cid
    assert report["active_version"] == "PRM-SA06-knowledge_qa-r1"
    assert report["active_hash"] and report["candidate_hash"]
    assert report["active_hash"] != report["candidate_hash"]
    cm = report["candidate_metrics"]
    am = report["active_metrics"]
    assert cm["decision_integrity"] == 1.0
    assert cm["decision_agreement"] == 1.0
    assert cm["llm_trace_rate"] == 1.0
    assert cm["format_complete_rate"] == 1.0
    assert cm["traceability_rate"] == 1.0
    assert cm["audit_integrity"] is True
    assert cm["degraded_rate"] == 0.0
    assert cm["budget_exceeded_rate"] == 0.0
    assert cm["failed_rate"] == 0.0
    assert am["decision_integrity"] == 1.0
    assert report["delta"]["decision_integrity"] == 0.0
    assert report["delta"]["degraded_rate"] == 0.0
    assert report["sample_count"] >= 2
    # 离线预算独立规格：2 次模型调用（命中场景各 1 次），不超过 4 次
    assert report["budget"]["spec"] == OFFLINE_BUDGET_NAME
    assert report["budget"]["calls_limit"] == 4
    assert report["budget"]["calls"] <= 4
    assert report["budget"]["calls"] == 2
    assert report["budget"]["compute_limit_pct"] == 10.0

    stored = engine.get_candidate(cid)
    assert stored["status"] == "shadow_passed"
    assert stored["run_count"] == 1
    assert stored["evaluated_at_ms"] is not None
    assert stored["eval_report"]["passed"] is True
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert s.evolution.registry.status(cid) == "shadow"

    audits = s.audit.query(action="evolution.eval.completed")
    assert len(audits) == 1
    assert audits[0].actor == "SA-05"
    assert audits[0].detail["candidate_id"] == cid
    assert audits[0].detail["passed"] is True
    assert audits[0].detail["hard_failures"] == []
    assert s.audit.verify_integrity() is True


def test_offline_budget_override_aborts_and_audits_then_retry_succeeds():
    s = _system()
    engine = s.evolution
    cand = engine.create_candidate(QA_SLOT, QA_VALID)
    cid = cand["candidate_id"]
    engine.set_offline_budget_override({"max_model_calls": 0})
    out = engine.evaluate_candidate(cid)
    assert out["passed"] is False
    assert out["status"] == "shadow_failed"
    assert out["hard_failures"] == ["budget_exceeded"]
    assert "离线预算超限中止" in out["annotation"]
    assert OFFLINE_BUDGET_NAME in out["annotation"]
    assert out["report"]["budget"]["calls_limit"] == 0
    audits = s.audit.query(action="evolution.budget_exceeded")
    assert len(audits) == 1
    assert audits[0].actor == "SA-05"
    assert audits[0].detail["candidate_id"] == cid
    assert audits[0].detail["budget"]["calls_limit"] == 0
    assert "离线预算超限中止" in audits[0].detail["annotation"]
    assert engine.get_candidate(cid)["run_count"] == 1
    # 预算未超限后重评可通过
    engine.set_offline_budget_override(None)
    out2 = engine.evaluate_candidate(cid)
    assert out2["passed"] is True
    assert out2["status"] == "shadow_passed"
    assert engine.get_candidate(cid)["run_count"] == 2


def _eval_policy(system: MASSystem, slot_id: str, value: float) -> dict:
    cand = system.evolution.create_candidate(slot_id, value, rationale="probe")
    assert cand["status"] == "created", cand["guard"]
    return system.evolution.evaluate_candidate(cand["candidate_id"])


def test_drift_reject_rate_policy_probes_pass_and_false_alarm_rejection():
    s = _system()
    out = _eval_policy(s, "policy:SA-08:drift_reject_rate", 0.20)
    assert out["passed"] is True
    assert out["hard_failures"] == []
    report = out["report"]
    assert report["kind"] == "policy"
    assert report["risk_class"] == "B"
    assert report["sample_count"] == 11
    assert report["candidate_metrics"]["missed_alarm_rate"] == 0.0
    assert report["candidate_metrics"]["false_alarm_rate"] == 0.0
    assert report["active_metrics"]["missed_alarm_rate"] == 0.0
    assert report["active_metrics"]["false_alarm_rate"] == 0.0
    assert report["candidate_metrics"]["decision_agreement"] < 1.0
    assert report["delta"]["decision_agreement"] < 0
    # counterexamples 记录决策发生变化的探针
    changes = [c for c in report["counterexamples"] if "probe" in c]
    assert len(changes) >= 1

    s2 = _system()
    bad = _eval_policy(s2, "policy:SA-08:drift_reject_rate", 0.10)
    assert bad["passed"] is False
    assert bad["status"] == "shadow_failed"
    assert "false_alarm_increased" in bad["hard_failures"]
    rep = bad["report"]
    assert rep["candidate_metrics"]["false_alarm_rate"] == pytest.approx(0.5)
    assert rep["active_metrics"]["false_alarm_rate"] == 0.0
    assert any(r["metric"] == "false_alarm_rate" for r in rep["regressions"])
    assert s2.evolution.registry.active_version("policy:SA-08:drift_reject_rate") == "POL-SA08-drift_reject_rate-r1"


def test_drift_confidence_policy_no_observable_effect_rejected():
    s = _system()
    out = _eval_policy(s, "policy:SA-08:drift_confidence_drop", 0.205)
    assert out["passed"] is False
    assert out["status"] == "shadow_failed"
    assert "no_observable_effect" in out["hard_failures"]
    rep = out["report"]
    assert rep["candidate_metrics"]["decision_agreement"] == 1.0
    assert rep["candidate_metrics"]["false_alarm_rate"] == 0.0
    assert rep["candidate_metrics"]["missed_alarm_rate"] == 0.0
    assert any(c.get("type") == "no_observable_effect" for c in rep["counterexamples"])


def test_verify_tolerance_policy_probes_pass_and_regression_rejection():
    s = _system()
    slot = "policy:SA-04:verify_tolerance_mm"
    out = _eval_policy(s, slot, 0.22)
    assert out["passed"] is True
    assert out["hard_failures"] == []
    rep = out["report"]
    assert rep["sample_count"] == 5
    assert rep["active_metrics"]["verify_convergence_rate"] == pytest.approx(0.4)
    assert rep["candidate_metrics"]["verify_convergence_rate"] == pytest.approx(0.6)
    assert rep["delta"]["verify_convergence_rate"] == pytest.approx(0.2)
    assert rep["candidate_metrics"]["decision_agreement"] == pytest.approx(0.8)

    s2 = _system()
    bad = _eval_policy(s2, slot, 0.15)
    assert bad["passed"] is False
    assert bad["status"] == "shadow_failed"
    assert "primary_metric_regressed" in bad["hard_failures"]
    rep2 = bad["report"]
    assert rep2["active_metrics"]["verify_convergence_rate"] == pytest.approx(0.4)
    assert rep2["candidate_metrics"]["verify_convergence_rate"] == pytest.approx(0.2)
    assert any(r["metric"] == "verify_convergence_rate" for r in rep2["regressions"])


def test_guard_rejected_and_failed_candidates_cannot_be_promoted():
    s = _system()
    engine = s.evolution
    # Guard 拒绝（超 max_delta）候选评估返回 rejected
    rejected = engine.create_candidate("policy:SA-08:drift_reject_rate", 0.25)
    assert rejected["status"] == "rejected"
    out = engine.evaluate_candidate(rejected["candidate_id"])
    assert out["status"] == "rejected"
    assert out["passed"] is False
    assert out["reason"] == "guard_rejected"
    prom = engine.promote(rejected["candidate_id"], approvers=["process", "production"])
    assert prom["decision"] == "rejected"
    assert prom["reason"] == "guard_rejected"
    assert s.evolution.registry.active_version("policy:SA-08:drift_reject_rate") == "POL-SA08-drift_reject_rate-r1"

    # 未评估候选不能直接转正
    created = engine.create_candidate("policy:SA-08:drift_reject_rate", 0.18)
    assert created["status"] == "created"
    prom2 = engine.promote(created["candidate_id"], approvers=["process", "production"])
    assert prom2["decision"] == "rejected"
    assert prom2["reason"] == "evaluation_required"

    # 影子评估未通过不能转正
    failed_c = engine.create_candidate("policy:SA-08:drift_reject_rate", 0.10)
    failed_eval = engine.evaluate_candidate(failed_c["candidate_id"])
    assert failed_eval["passed"] is False
    prom3 = engine.promote(failed_c["candidate_id"], approvers=["process", "production"])
    assert prom3["decision"] == "rejected"
    assert prom3["reason"] == "eval_not_passed"
    assert "false_alarm_increased" in prom3["detail"]
    assert s.evolution.registry.active_version("policy:SA-08:drift_reject_rate") == "POL-SA08-drift_reject_rate-r1"

    with pytest.raises(KeyError):
        engine.evaluate_candidate("CAND-UNKNOWN")
    with pytest.raises(KeyError):
        engine.promote("CAND-UNKNOWN")


def test_shadow_evaluation_writes_report_to_disk_with_persistence(tmp_path):
    s = _system(evolution_dir=tmp_path)
    engine = s.evolution
    cand = engine.create_candidate(QA_SLOT, QA_VALID)
    cid = cand["candidate_id"]
    out = engine.evaluate_candidate(cid)
    assert out["passed"] is True
    report_path = tmp_path / "reports" / f"{cid}.json"
    assert report_path.exists()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["candidate_id"] == cid
    assert data["passed"] is True
    assert data["slot_id"] == QA_SLOT
    assert data["hard_failures"] == []
    assert data["budget"]["spec"] == OFFLINE_BUDGET_NAME
    assert (tmp_path / "events.jsonl").exists()
    assert (tmp_path / "snapshot.json").exists()
