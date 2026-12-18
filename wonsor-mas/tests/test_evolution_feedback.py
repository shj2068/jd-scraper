"""反馈账本与在线被动采集：只记录、只读现役版本，不触发在线改写。"""
from __future__ import annotations

import pytest

from wonsor_mas.core.clock import Clock
from wonsor_mas.evolution import (
    SLOT_SPECS,
    FeedbackLedger,
    record_matches_slot,
)
from wonsor_mas.evolution.engine import EvolutionEngine
from wonsor_mas.runtime.system import MASSystem


def _long_token(system, seam_id: str):
    return system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0, seam_id=seam_id,
    )


def test_feedback_ledger_append_duplicate_export_load():
    clock = Clock()
    ledger = FeedbackLedger(clock)
    clock.advance(120.0)
    r1 = ledger.append("task", target="task", value={"status": "SUCCEEDED"})
    assert r1["feedback_id"].startswith("FB")
    assert r1["at_ms"] == 120.0
    assert r1["source"] == "api"
    assert ledger.count() == 1 and ledger.count(kind="task") == 1
    assert ledger.count(kind="qa") == 0

    r2 = ledger.append("qa", target="SA-06", agents="SA-06", slot_id="prompt:SA-06:knowledge_qa")
    assert r2["agents"] == ["SA-06"]
    assert ledger.records(kind="qa") == [r2]
    assert ledger.records(agent="SA-06") == [r2]
    assert ledger.records(slot_id="prompt:SA-06:knowledge_qa") == [r2]
    assert ledger.records(task_kind="qa") == []

    with pytest.raises(ValueError):
        ledger.append("qa", feedback_id=r2["feedback_id"])
    with pytest.raises(ValueError):
        ledger.append("")

    exported = ledger.export_records()
    assert len(exported) == 2
    other = FeedbackLedger(clock)
    other.load_records(exported)
    assert other.export_records() == exported
    with pytest.raises(ValueError):
        other.append("task", feedback_id=r2["feedback_id"])


def test_record_matches_slot_rules():
    qa_spec = SLOT_SPECS["prompt:SA-06:knowledge_qa"]
    drift_prompt_spec = SLOT_SPECS["prompt:SA-03:drift_review"]
    drift_policy_spec = SLOT_SPECS["policy:SA-08:drift_reject_rate"]

    # 显式 slot_id 优先，精确匹配
    explicit = {"slot_id": "prompt:SA-06:knowledge_qa", "task_kind": "drift", "agents": ["SA-03"]}
    assert record_matches_slot(explicit, qa_spec) is True
    assert record_matches_slot(explicit, drift_prompt_spec) is False

    # 无显式 slot：task_kind 必须在槽位的 feedback_task_keys 中
    assert record_matches_slot(
        {"task_kind": "qa", "agents": ["SA-06"]}, qa_spec
    ) is True
    assert record_matches_slot(
        {"task_kind": "qa", "agents": ["SA-03"]}, qa_spec
    ) is False
    assert record_matches_slot(
        {"task_kind": "drift", "agents": ["SA-03"]}, drift_prompt_spec
    ) is True
    assert record_matches_slot(
        {"task_kind": "drift", "agents": ["SA-08"]}, drift_policy_spec
    ) is True
    # 单一 agent 也可（字符串或 agent 字段）
    assert record_matches_slot(
        {"task_kind": "drift", "agent": "SA-08"}, drift_policy_spec
    ) is True
    # 任务类型不符即使 agent 匹配也不关联
    assert record_matches_slot(
        {"task_kind": "weld", "agents": ["SA-06"]}, qa_spec
    ) is False
    # 无 agents 时回退 target 匹配（或 target 为空）
    assert record_matches_slot(
        {"task_kind": "qa", "target": "SA-06"}, qa_spec
    ) is True
    assert record_matches_slot(
        {"task_kind": "qa", "target": "SA-03"}, qa_spec
    ) is False
    assert record_matches_slot({"task_kind": "qa"}, qa_spec) is True
    # 其他槽位不串扰
    assert record_matches_slot(
        {"task_kind": "qa", "agents": ["SA-06"]}, drift_prompt_spec
    ) is False


def test_record_feedback_fills_active_versions_and_does_not_write_active():
    engine = EvolutionEngine(Clock())
    pset = engine.registry.prompt_set_version()
    plset = engine.registry.policy_set_version()
    before = engine.registry.export_state()
    rec = engine.record_feedback(
        "qa", target="SA-06", slot_id="prompt:SA-06:knowledge_qa",
        value={"certain": True, "citation_count": 1},
    )
    assert rec["active_version"] == "PRM-SA06-knowledge_qa-r1"
    assert rec["active_versions"] == {"prompt": pset, "policy": plset}
    # 只追加反馈，不改变任何现役版本/集合版本
    assert engine.registry.export_state() == before
    rec2 = engine.record_feedback(
        "task", target="task", value={"status": "SUCCEEDED"},
        active_version="custom", active_versions={"prompt": "x"},
    )
    assert rec2["active_version"] == "custom"
    assert rec2["active_versions"] == {"prompt": "x"}
    assert engine.feedback.count() == 2
    assert engine.feedback.records(kind="qa") == [rec]


def test_qa_query_auto_collects_task_feedback_and_analyze_counts():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    assert system.evolution.feedback.count(kind="task") == 0
    qa = system.submit_knowledge_query("未熔透 熔深不足")
    assert qa.status == "SUCCEEDED"
    recs = system.evolution.feedback.records(kind="task")
    assert len(recs) == 1
    rec = recs[0]
    assert rec["target"] == "task"
    assert rec["task_kind"] == "qa"
    assert rec["event_type"] == "knowledge.query"
    assert rec["agents"] == ["SA-06"]
    assert rec["source"] == "orchestrator"
    assert rec["evidence"] == qa.task_id
    assert rec["active_version"] == ""
    assert rec["value"]["certain"] is True
    assert rec["value"]["citation_count"] >= 1
    assert rec["value"]["status"] == "SUCCEEDED"
    assert rec["value"]["degraded"] is False

    analysis = system.evolution.analyze(["prompt:SA-06:knowledge_qa"])[
        "prompt:SA-06:knowledge_qa"
    ]
    assert analysis["related_feedback"] == 1
    assert analysis["threshold"] == 30
    assert analysis["ready"] is False
    assert analysis["feedback_stats"]["total"] == 1
    assert analysis["feedback_stats"]["task_records"] == 1
    assert analysis["feedback_stats"]["degraded_rate"] == 0.0

    # 不确定回答同样被记录，且 value 反映 uncertain
    qa2 = system.submit_knowledge_query("外星人焊接")
    assert qa2.result["certain"] is False
    recs2 = system.evolution.feedback.records(kind="task")
    assert len(recs2) == 2
    assert recs2[-1]["value"]["certain"] is False
    assert recs2[-1]["value"]["citation_count"] == 0

    # 补足至阈值 30 后 ready
    for _ in range(28):
        system.submit_knowledge_query("未熔透")
    analysis = system.evolution.analyze(["prompt:SA-06:knowledge_qa"])[
        "prompt:SA-06:knowledge_qa"
    ]
    assert analysis["related_feedback"] == 30
    assert analysis["ready"] is True
    assert system.evolution.registry.active_version("prompt:SA-06:knowledge_qa") == "PRM-SA06-knowledge_qa-r1"


def test_drift_alert_auto_collects_feedback_for_prompt_and_policy_slots():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    d = system.submit_drift_alert(metrics={"reject_rate": 0.2})
    assert d.status == "SUCCEEDED"
    recs = system.evolution.feedback.records(kind="task")
    assert len(recs) == 1
    rec = recs[0]
    assert rec["task_kind"] == "drift"
    assert rec["event_type"] == "drift.alert"
    assert set(rec["agents"]) >= {"SA-08", "SA-03", "SA-06"}
    assert rec["value"]["drift"]["metric"] == "reject_rate"
    assert rec["value"]["drift"]["severity"] == "medium"
    assert rec["value"]["drift"]["value"] == 0.2
    assert rec["value"]["drift"]["threshold"] == 0.15
    assert rec["value"]["outcome"] == "阈值调整建议"

    analysis = system.evolution.analyze([
        "prompt:SA-03:drift_review",
        "prompt:SA-06:8d_final",
        "policy:SA-08:drift_reject_rate",
        "policy:SA-08:drift_confidence_drop",
    ])
    for slot in analysis:
        assert analysis[slot]["related_feedback"] == 1, slot
    assert analysis["policy:SA-08:drift_reject_rate"]["threshold"] == 100
    assert analysis["policy:SA-08:drift_reject_rate"]["ready"] is False


def test_next_seam_verify_done_auto_collects_verify_feedback():
    s = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    token = _long_token(s, seam_id="S-NG-1")
    t = s.run_observation(seam_id="S-NG-1", keyhole_mean_mm=0.85, auth_token=token)
    assert t.status == "SUCCEEDED"
    t2 = s.run_observation(seam_id="S-OK-2", keyhole_mean_mm=1.2)
    assert t2.status == "SUCCEEDED"
    verify_msgs = [m for m in s.messages if m.contract == "verify.done"]
    assert len(verify_msgs) == 1
    v = verify_msgs[0]

    verify_recs = s.evolution.feedback.records(kind="verify")
    assert len(verify_recs) == 1
    rec = verify_recs[0]
    assert rec["slot_id"] == "policy:SA-04:verify_tolerance_mm"
    assert rec["target"] == "SA-04"
    assert rec["agents"] == ["SA-04"]
    assert rec["task_kind"] == "verify"
    assert rec["source"] == "orchestrator"
    assert rec["value"]["seam_id"] == "S-NG-1"
    assert rec["value"]["converged"] == v.payload["converged"]
    assert rec["value"]["recommendation"] == v.payload["recommendation"]
    assert rec["value"]["predicted_mm"] == v.payload["predicted_mm"]
    assert rec["value"]["measured_mm"] == v.payload["measured_mm"]
    assert rec["active_version"] == "POL-SA04-verify_tolerance_mm-r1"

    analysis = s.evolution.analyze(["policy:SA-04:verify_tolerance_mm"])[
        "policy:SA-04:verify_tolerance_mm"
    ]
    assert analysis["related_feedback"] >= 3  # 两条任务反馈（anomaly/weld）+ verify 一条
    assert analysis["threshold"] == 100
    assert analysis["ready"] is False


def test_feedback_thresholds_prompt_30_policy_100():
    engine = EvolutionEngine(Clock())
    prompt_slot = "prompt:SA-06:knowledge_qa"
    policy_slot = "policy:SA-08:drift_reject_rate"
    for i in range(29):
        engine.record_feedback("task", task_kind="qa", agents=["SA-06"])
    a = engine.analyze([prompt_slot])[prompt_slot]
    assert a["related_feedback"] == 29 and a["ready"] is False
    engine.record_feedback("task", task_kind="qa", agents=["SA-06"])
    a = engine.analyze([prompt_slot])[prompt_slot]
    assert a["related_feedback"] == 30 and a["ready"] is True

    for _ in range(99):
        engine.record_feedback("task", task_kind="drift", agents=["SA-08"])
    p = engine.analyze([policy_slot])[policy_slot]
    assert p["related_feedback"] == 99 and p["ready"] is False
    engine.record_feedback("task", task_kind="drift", agents=["SA-08"])
    p = engine.analyze([policy_slot])[policy_slot]
    assert p["related_feedback"] == 100 and p["ready"] is True
    assert engine.analyze()[prompt_slot]["threshold"] == 30
    assert engine.analyze()[policy_slot]["threshold"] == 100
