"""实时自动触发：反馈达到阈值后自动推进候选与影子评估，失败隔离且不占主预算。"""
from __future__ import annotations

import json

import pytest

from wonsor_mas.core.budget import BUDGET_SPECS
from wonsor_mas.evolution.budget import OFFLINE_BUDGET_NAME, OFFLINE_BUDGET_SPECS
from wonsor_mas.runtime.system import MASSystem

QA_SLOT = "prompt:SA-06:knowledge_qa"
DRIFT_SLOT = "policy:SA-08:drift_reject_rate"
CONFIDENCE_SLOT = "policy:SA-08:drift_confidence_drop"


def _system(**kwargs) -> MASSystem:
    params = dict(level="L2", seed_demo=True, auto_confirm=True)
    params.update(kwargs)
    return MASSystem(**params)


def _slot_candidates(system: MASSystem, slot_id: str) -> list[dict]:
    engine = system.evolution
    return [
        engine.get_candidate(cid)
        for cid in engine.candidate_order
        if engine.candidates[cid].slot_id == slot_id
    ]


def _events(tmp_path) -> list[dict]:
    text = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# --------------------------------------------------------------------------- 阈值自动触发
def test_prompt_threshold_auto_triggers_candidate_and_shadow_eval_without_promoting():
    s = _system()
    assert s.evolution.auto_trigger is True
    status = s.evolution_status()
    assert status["auto_trigger"] is True
    assert status["auto_trigger_watermarks"] == {}

    for _ in range(29):
        task = s.submit_knowledge_query("未熔透 熔深不足")
        assert task.status == "SUCCEEDED"
    analysis = s.evolution.analyze([QA_SLOT])[QA_SLOT]
    assert analysis["related_feedback"] == 29
    assert analysis["ready"] is False
    assert s.evolution.candidates == {}
    assert s.evolution_status()["auto_trigger_watermarks"] == {}

    # 第 30 条反馈使槽位就绪：记录反馈后自动推进 候选 → 影子评估
    t30 = s.submit_knowledge_query("未熔透 熔深不足")
    assert t30.status == "SUCCEEDED"
    assert t30.result["certain"] is True
    cands = _slot_candidates(s, QA_SLOT)
    assert len(cands) == 1
    cand = cands[0]
    assert cand["candidate_id"] == "PRM-SA06-knowledge_qa-r2"
    assert cand["status"] == "shadow_passed"
    assert cand["eval_report"]["passed"] is True
    assert cand["eval_report"]["hard_failures"] == []
    # 默认 auto_promote=False：自动触发不转正、不进入人工队列、现役仍为 r1
    assert cand["promotion"] == {}
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert s.evolution.manual_queue == []
    assert s.evolution_status()["auto_trigger_watermarks"] == {QA_SLOT: 30}

    audits = s.audit.query(action="evolution.auto_triggered")
    assert len(audits) == 1
    assert audits[0].actor == "EVOLUTION"
    assert audits[0].detail["slot_id"] == QA_SLOT
    assert audits[0].detail["feedback_count"] == 30
    assert audits[0].detail["threshold"] == 30
    assert audits[0].detail["candidate_ids"] == [cand["candidate_id"]]
    assert audits[0].detail["statuses"] == ["shadow_passed"]
    assert s.audit.verify_integrity() is True

    # 同一阈值窗口内的后续反馈不重复生成候选/重复影子评估
    t31 = s.submit_knowledge_query("未熔透 熔深不足")
    assert t31.status == "SUCCEEDED"
    assert len(_slot_candidates(s, QA_SLOT)) == 1
    assert s.evolution_status()["auto_trigger_watermarks"] == {QA_SLOT: 30}
    assert len(s.audit.query(action="evolution.auto_triggered")) == 1


def test_policy_threshold_100_auto_triggers_policy_candidate_and_shadow_eval():
    s = _system()
    for _ in range(99):
        s.record_feedback("task", task_kind="drift", agents=["SA-08"])
    assert s.evolution.candidates == {}
    assert s.evolution_status()["auto_trigger_watermarks"] == {}

    # 第 100 条反馈使 policy:SA-08 策略槽位就绪（提示词槽位阈值 30，但与此反馈的 agent 不匹配）
    s.record_feedback("task", task_kind="drift", agents=["SA-08"])
    cands = _slot_candidates(s, DRIFT_SLOT)
    assert len(cands) == 1
    cand = cands[0]
    assert cand["candidate_version"] == "POL-SA08-drift_reject_rate-r2"
    assert cand["status"] == "shadow_passed"
    assert cand["eval_report"]["passed"] is True
    assert cand["proposed_content"] == pytest.approx(0.17)
    assert cand["promotion"] == {}
    assert s.evolution.registry.active_version(DRIFT_SLOT) == "POL-SA08-drift_reject_rate-r1"
    watermarks = s.evolution_status()["auto_trigger_watermarks"]
    assert watermarks[DRIFT_SLOT] == 100
    assert watermarks[CONFIDENCE_SLOT] == 100
    assert QA_SLOT not in watermarks
    assert s.evolution.manual_queue == []
    audits = s.audit.query(action="evolution.auto_triggered")
    assert {a.detail["slot_id"] for a in audits} == {DRIFT_SLOT, CONFIDENCE_SLOT}
    assert all(a.detail["threshold"] == 100 for a in audits)


# --------------------------------------------------------------------------- 开关与禁用
def test_auto_trigger_switch_off_and_runtime_toggle():
    s = _system(auto_trigger=False)
    assert s.evolution.auto_trigger is False
    status = s.evolution_status()
    assert status["auto_trigger"] is False
    for _ in range(30):
        task = s.submit_knowledge_query("未熔透 熔深不足")
        assert task.status == "SUCCEEDED"
    assert s.evolution.candidates == {}
    assert s.evolution_status()["auto_trigger_watermarks"] == {}
    assert s.audit.query(action="evolution.auto_triggered") == []

    # 关闭自动触发时手动 tick 仍可用
    res = s.evolution_tick([QA_SLOT])
    assert len(res) == 1
    assert res[0]["status"] == "shadow_passed"
    assert res[0]["candidate_id"] == "PRM-SA06-knowledge_qa-r2"

    # 运行期开启：29 条未触发，开启后第 30 条自动推进
    s2 = _system(auto_trigger=False)
    for _ in range(29):
        s2.submit_knowledge_query("未熔透 熔深不足")
    assert s2.evolution.candidates == {}
    s2.set_auto_trigger(True)
    assert s2.evolution_status()["auto_trigger"] is True
    task = s2.submit_knowledge_query("未熔透 熔深不足")
    assert task.status == "SUCCEEDED"
    assert len(_slot_candidates(s2, QA_SLOT)) == 1
    s2.set_auto_trigger(False)
    assert s2.evolution.auto_trigger is False
    assert s2.evolution_status()["auto_trigger"] is False


def test_disabled_evolution_ignores_auto_trigger_and_keeps_production_behavior(tmp_path):
    target = tmp_path / "disabled-auto"
    s = _system(
        evolution_enabled=False, evolution_dir=target, auto_trigger=True,
    )
    assert s.evolution is None
    assert s.orchestrator.on_task_complete is None
    assert s.world.prompts is None
    assert s.world.policies is None
    status = s.evolution_status()
    assert status["enabled"] is False
    assert status["auto_trigger"] is False
    assert status["auto_trigger_watermarks"] == {}
    with pytest.raises(RuntimeError) as excinfo:
        s.set_auto_trigger(True)
    assert "自进化未启用" in str(excinfo.value)
    for _ in range(30):
        task = s.submit_knowledge_query("未熔透 熔深不足")
        assert task.status == "SUCCEEDED"
    assert s.audit.query(action_prefix="evolution.") == []
    assert "evolution" not in s.snapshot(include_evolution=True)
    assert not target.exists()


# --------------------------------------------------------------------------- 失败隔离与预算
def test_auto_trigger_failure_is_isolated_and_audited(monkeypatch):
    s = _system()
    engine = s.evolution
    for _ in range(29):
        assert s.submit_knowledge_query("未熔透 熔深不足").status == "SUCCEEDED"

    original_tick = engine.tick

    def boom(slots=None, **kwargs):
        raise RuntimeError("shadow boom")

    monkeypatch.setattr(engine, "tick", boom)
    t30 = s.submit_knowledge_query("未熔透 熔深不足")
    # 主任务成功且结果完整，自动触发异常不影响反馈落账与水位推进
    assert t30.status == "SUCCEEDED"
    assert t30.result["certain"] is True
    assert len(t30.result.get("citations") or []) >= 1
    assert s.evolution.feedback.count() == 30
    assert s.evolution.candidates == {}
    assert s.evolution_status()["auto_trigger_watermarks"] == {QA_SLOT: 30}
    failures = s.audit.query(action="evolution.auto_trigger_failed")
    assert len(failures) == 1
    assert failures[0].actor == "EVOLUTION"
    assert failures[0].detail["slot_id"] == QA_SLOT
    assert failures[0].detail["feedback_count"] == 30
    assert failures[0].detail["threshold"] == 30
    assert "shadow boom" in failures[0].detail["error"]
    assert s.audit.verify_integrity() is True

    # 水位窗口内不逐条重试失败；恢复后手动 tick 仍可推进
    t31 = s.submit_knowledge_query("未熔透 熔深不足")
    assert t31.status == "SUCCEEDED"
    assert s.evolution.candidates == {}
    assert len(s.audit.query(action="evolution.auto_trigger_failed")) == 1
    monkeypatch.setattr(engine, "tick", original_tick)
    res = s.evolution_tick([QA_SLOT])
    assert res[0]["status"] == "shadow_passed"


def test_auto_trigger_does_not_consume_production_six_tier_budgets():
    on = _system(auto_trigger=True)
    off = _system(auto_trigger=False)
    for _ in range(30):
        t_on = on.submit_knowledge_query("未熔透 熔深不足")
        t_off = off.submit_knowledge_query("未熔透 熔深不足")
        assert t_on.status == t_off.status == "SUCCEEDED"
    assert len(_slot_candidates(on, QA_SLOT)) == 1
    assert off.evolution.candidates == {}
    # 主任务集合与每个任务的六档预算快照完全一致：影子评估不占产线主预算
    assert len(on.tasks()) == len(off.tasks()) == 30
    assert [t.budget_snapshots for t in on.tasks()] == [t.budget_snapshots for t in off.tasks()]
    for task in on.tasks():
        for spec_name in task.budget_snapshots:
            assert spec_name in BUDGET_SPECS
    assert OFFLINE_BUDGET_NAME not in BUDGET_SPECS
    assert len(BUDGET_SPECS) == 6
    assert set(OFFLINE_BUDGET_SPECS) == {OFFLINE_BUDGET_NAME}
    # 自动触发产生的影子评估使用独立离线预算
    report = _slot_candidates(on, QA_SLOT)[0]["eval_report"]
    assert report["budget"]["spec"] == OFFLINE_BUDGET_NAME
    assert report["budget"]["calls"] <= report["budget"]["calls_limit"]
    assert report["budget"]["latency_ms"] <= report["budget"]["latency_limit_ms"]


# --------------------------------------------------------------------------- 转正规则
def test_auto_trigger_does_not_promote_when_auto_promote_disabled_even_with_token():
    s = _system()
    assert s.evolution.auto_promote is False
    tok = s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"),
        subject="prompt", ttl_ms=1_000_000_000.0,
    )
    for _ in range(30):
        assert s.submit_knowledge_query("未熔透 熔深不足").status == "SUCCEEDED"
    cands = _slot_candidates(s, QA_SLOT)
    assert len(cands) == 1
    assert cands[0]["status"] == "shadow_passed"
    assert cands[0]["promotion"] == {}
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert s.evolution.manual_queue == []
    # 事后显式转正（带令牌）仍按原规则生效
    res = s.promote_evolution(cands[0]["candidate_id"], token=tok)
    assert res["decision"] == "promoted"
    assert res["mode"] == "evolution_token"
    assert s.evolution.registry.active_version(QA_SLOT) == cands[0]["candidate_id"]


def test_auto_trigger_with_auto_promote_true_respects_token_and_b_class_rule():
    # A 类：auto_promote=True 且存在有效预授权令牌时沿用既有规则自动转正
    s = _system(auto_promote=True)
    s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"),
        subject="prompt", ttl_ms=1_000_000_000.0,
    )
    for _ in range(30):
        assert s.submit_knowledge_query("未熔透 熔深不足").status == "SUCCEEDED"
    cands = _slot_candidates(s, QA_SLOT)
    assert len(cands) == 1
    assert cands[0]["status"] == "promoted"
    assert cands[0]["promotion"]["decision"] == "promoted"
    assert cands[0]["promotion"]["mode"] == "evolution_token"
    assert s.evolution.registry.active_version(QA_SLOT) == cands[0]["candidate_id"]
    assert s.evolution.manual_queue == []

    # B 类：即使 auto_promote=True 且有策略令牌，自动触发也绝不自动转正
    sb = _system(auto_promote=True)
    sb.grant_evolution_token(
        DRIFT_SLOT, 0.05, ("process", "production"),
        subject="policy", ttl_ms=1_000_000_000.0,
    )
    for _ in range(100):
        sb.record_feedback("task", task_kind="drift", agents=["SA-08"])
    bcands = _slot_candidates(sb, DRIFT_SLOT)
    assert len(bcands) == 1
    assert bcands[0]["status"] == "shadow_passed"
    assert bcands[0]["promotion"] == {}
    assert sb.evolution.registry.active_version(DRIFT_SLOT) == "POL-SA08-drift_reject_rate-r1"
    assert sb.evolution.manual_queue == []


# --------------------------------------------------------------------------- 持久化与恢复
def test_auto_trigger_watermark_persists_and_survives_event_replay(tmp_path):
    s1 = _system(evolution_dir=tmp_path)
    for _ in range(30):
        assert s1.submit_knowledge_query("未熔透 熔深不足").status == "SUCCEEDED"
    assert len(_slot_candidates(s1, QA_SLOT)) == 1
    assert s1.evolution_status()["auto_trigger_watermarks"] == {QA_SLOT: 30}
    assert any(e["event_type"] == "auto_trigger.done" for e in _events(tmp_path))
    state1 = s1.evolution.export_state()

    # 重启（从快照恢复）：水位与候选还原，继续反馈不重复触发
    s2 = _system(evolution_dir=tmp_path)
    assert s2.evolution.export_state() == state1
    assert s2.evolution_status()["auto_trigger_watermarks"] == {QA_SLOT: 30}
    assert len(_slot_candidates(s2, QA_SLOT)) == 1
    t31 = s2.submit_knowledge_query("未熔透 熔深不足")
    assert t31.status == "SUCCEEDED"
    assert len(_slot_candidates(s2, QA_SLOT)) == 1
    assert s2.evolution_status()["auto_trigger_watermarks"] == {QA_SLOT: 30}

    # 删除快照后按事件日志重放恢复：auto_trigger.done 还原水位
    (tmp_path / "snapshot.json").unlink()
    s3 = _system(evolution_dir=tmp_path)
    st3 = s3.evolution_status()
    assert st3["persistence"]["tampered"] is False
    assert st3["persistence"]["integrity"] is True
    assert st3["auto_trigger_watermarks"] == {QA_SLOT: 30}
    assert len(_slot_candidates(s3, QA_SLOT)) == 1
    restored = s3.audit.query(action="evolution.store.restored")
    assert len(restored) == 1
    t32 = s3.submit_knowledge_query("未熔透 熔深不足")
    assert t32.status == "SUCCEEDED"
    assert len(_slot_candidates(s3, QA_SLOT)) == 1
    assert s3.evolution_status()["auto_trigger_watermarks"] == {QA_SLOT: 30}
