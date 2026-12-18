"""提示词/策略接线：未启用进化时生产行为完全不变；启用后在线只读现役版本。"""
from __future__ import annotations

from wonsor_mas.runtime.system import MASSystem

_BASE_SNAPSHOT_KEYS = {
    "level", "tasks_total", "task_status", "event_bus", "app_bus",
    "audit_records", "audit_integrity", "archive_seams", "experiment_samples",
    "model_active", "frozen", "messages",
}


def test_disabled_evolution_keeps_production_behavior_unchanged():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
    assert system.world.prompts is None
    assert system.world.policies is None
    assert system.world.evolution is None
    assert system.evolution is None
    assert system.orchestrator.on_task_complete is None
    assert system.world.models.on_rollback is None

    bundle = system.models.active_bundle()
    assert "prompt_set_version" not in bundle
    assert "policy_set_version" not in bundle
    assert set(bundle) == {
        "version", "judgement", "threshold_version", "feature_version",
        "response_surface", "policy", "status", "published_by",
        "published_at_ms", "activated_at_ms",
    }

    assert set(system.snapshot()) == _BASE_SNAPSHOT_KEYS
    assert set(system.snapshot(include_evolution=True)) == _BASE_SNAPSHOT_KEYS

    qa = system.submit_knowledge_query("未熔透 熔深不足")
    assert qa.status == "SUCCEEDED"
    assert qa.result["certain"] is True
    call = [c for c in system.llm.calls if c["task"] == "knowledge_qa"][-1]
    assert call["prompt_version"] == ""
    assert call["template_hash"] == ""

    status = system.evolution_status()
    assert status["enabled"] is False
    assert status["persistence"]["enabled"] is False
    assert status["active"] == {}
    assert status["slots"] == []
    assert system.evolution_history()["feedback"] == []
    for fn in (
        lambda: system.evolution_tick(),
        lambda: system.record_feedback("task"),
        lambda: system.promote_evolution("CAND-x"),
        lambda: system.rollback_evolution(),
        lambda: system.evolution_guard({}),
    ):
        try:
            fn()
        except RuntimeError as exc:
            assert "自进化未启用" in str(exc)
        else:
            raise AssertionError("禁用进化时门面方法应抛 RuntimeError")

    # 漂移与验证仍使用原始内置常量
    d = system.submit_drift_alert(metrics={"reject_rate": 0.16})
    assert d.result["alert"]["metric"] == "reject_rate"
    assert d.result["alert"]["threshold"] == 0.15
    assert system.agents["SA-04"]._verify_tolerance() == 0.2


def test_enabled_evolution_wires_registries_and_keeps_snapshot_shape():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    assert system.evolution is not None
    assert system.world.prompts is not None
    assert system.world.policies is not None
    assert callable(system.orchestrator.on_task_complete)
    assert callable(system.world.models.on_rollback)
    assert set(system.snapshot()) == _BASE_SNAPSHOT_KEYS
    snap = system.snapshot(include_evolution=True)
    assert set(snap) == _BASE_SNAPSHOT_KEYS | {"evolution"}
    assert snap["evolution"]["enabled"] is True

    bundle = system.models.active_bundle()
    assert bundle["prompt_set_version"] == system.evolution.registry.prompt_set_version()
    assert bundle["policy_set_version"] == system.evolution.registry.policy_set_version()
    assert bundle["prompt_set_version"].startswith("PSET-")
    assert bundle["policy_set_version"].startswith("PLSET-")


def test_llm_calls_record_prompt_version_and_template_hash():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    qa = system.submit_knowledge_query("未熔透 熔深不足")
    assert qa.status == "SUCCEEDED"
    calls = [c for c in system.llm.calls if c["task"] == "knowledge_qa"]
    assert len(calls) == 1
    call = calls[0]
    assert call["agent"] == "SA-06"
    assert call["prompt_version"] == "PRM-SA06-knowledge_qa-r1"
    rec = system.evolution.registry.active_record("prompt:SA-06:knowledge_qa")
    assert call["template_hash"] == rec["content_hash"]
    assert len(call["template_hash"]) == 64

    d = system.submit_drift_alert(metrics={"reject_rate": 0.2})
    assert d.status == "SUCCEEDED"
    by_task = {c["task"]: c for c in system.llm.calls}
    assert by_task["drift_review"]["prompt_version"] == "PRM-SA03-drift_review-r1"
    assert by_task["drift_review"]["agent"] == "SA-03"
    assert by_task["drift_review"]["template_hash"] == system.evolution.registry.active_record(
        "prompt:SA-03:drift_review"
    )["content_hash"]
    assert by_task["8d_final"]["prompt_version"] == "PRM-SA06-8d_final-r1"
    assert by_task["8d_final"]["agent"] == "SA-06"
    assert by_task["8d_final"]["template_hash"] == system.evolution.registry.active_record(
        "prompt:SA-06:8d_final"
    )["content_hash"]


def test_activated_prompt_version_is_used_by_next_qa():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    slot = "prompt:SA-06:knowledge_qa"
    r2 = system.evolution.registry.publish_version(
        slot,
        "请依据出处作答 query={query} top={mode_code} {name} root_cause={root_cause}",
        author="SA-05",
    )
    system.evolution.registry.activate(r2["version_id"], writer="SA-08", reason="test")
    qa = system.submit_knowledge_query("未熔透 熔深不足")
    assert qa.status == "SUCCEEDED"
    call = [c for c in system.llm.calls if c["task"] == "knowledge_qa"][-1]
    assert call["prompt_version"] == r2["version_id"]
    assert call["template_hash"] == r2["content_hash"]
    rendered = system.world.prompts.render(
        "SA-06", "knowledge_qa",
        query="未熔透 熔深不足", mode_code="FM-001", name="未熔透（熔深不足）",
        root_cause="热输入不足或焊速偏快导致熔深低于下限",
    )
    assert rendered.version_id == r2["version_id"]
    assert rendered.text.startswith("请依据出处作答")


def test_sa08_drift_threshold_policy_override_takes_effect():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    slot = "policy:SA-08:drift_reject_rate"
    # 基线阈值 0.15：0.16 触发告警
    d = system.submit_drift_alert(metrics={"reject_rate": 0.16})
    assert d.result["alert"]["metric"] == "reject_rate"
    assert d.result["alert"]["threshold"] == 0.15
    assert d.result["alert"]["severity"] == "medium"

    rec = system.evolution.registry.publish_version(slot, 0.25, author="SA-05")
    system.evolution.registry.activate(rec["version_id"], writer="SA-08", reason="test")
    assert system.world.policies.value(slot) == 0.25
    assert system.world.policies.active_version(slot) == rec["version_id"]

    # 阈值提升至 0.25 后，0.16 不再触发；0.26 以 0.25 为新阈值触发
    d2 = system.submit_drift_alert(metrics={"reject_rate": 0.16})
    assert d2.result["alert"]["metric"] == "none"
    assert d2.result["alert"]["severity"] == "low"
    d3 = system.submit_drift_alert(metrics={"reject_rate": 0.26})
    assert d3.result["alert"]["metric"] == "reject_rate"
    assert d3.result["alert"]["threshold"] == 0.25
    assert d3.result["alert"]["severity"] == "medium"


def test_sa04_verify_tolerance_policy_override_takes_effect():
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    agent = system.agents["SA-04"]
    slot = "policy:SA-04:verify_tolerance_mm"
    assert agent._verify_tolerance() == 0.2

    agent.pending_verify = {"seam_id": "S-OLD", "predicted_mm": 1.43, "change_seq": 1}
    msgs = agent.on_next_result(
        {"seam_id": "S-NEXT", "penetration_mm": 1.20},
        trace_key="S-OLD|verify", task_id="T-VERIFY-1",
    )
    assert len(msgs) == 1
    payload = msgs[0].payload
    assert payload["converged"] is False
    assert payload["recommendation"] == "回滚"
    assert abs(payload["measured_mm"] - payload["predicted_mm"]) > 0.2

    rec = system.evolution.registry.publish_version(slot, 0.25, author="SA-05")
    system.evolution.registry.activate(rec["version_id"], writer="SA-08", reason="test")
    assert agent._verify_tolerance() == 0.25

    agent.pending_verify = {"seam_id": "S-OLD-2", "predicted_mm": 1.43, "change_seq": 2}
    msgs2 = agent.on_next_result(
        {"seam_id": "S-NEXT-2", "penetration_mm": 1.20},
        trace_key="S-OLD-2|verify", task_id="T-VERIFY-2",
    )
    payload2 = msgs2[0].payload
    assert payload2["converged"] is True
    assert payload2["recommendation"] == "保留"
    assert agent.non_convergence_streak == 0
