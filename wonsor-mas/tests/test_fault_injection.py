"""验收五：故障注入 —— 子智能体停用逐级降级、总线离线缓冲、写通道故障回滚/降级、越权改判拒绝。"""
from __future__ import annotations

import pytest

from wonsor_mas.core.errors import ConclusionOverrideError


def _grant(system):
    return system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )


def test_sa01_unavailable_counts_missed_seams_and_freezes_after_three(make_system):
    s = make_system("L2")
    s.disable_agent("SA-01")
    for i in range(3):
        t = s.run_observation(seam_id=f"F1-{i}", keyhole_mean_mm=1.2)
        assert t.status == "DEGRADED"
        assert t.result["outcome"] == "perception_unavailable"
        assert t.path == []
        assert any("SA-01 不可用" in a for a in t.annotations)
        assert t.result.get("degraded") is True
    assert s.guardian.missed_seams == 3
    assert s.guardian.is_frozen() is False

    # 第 4 条缝缺失 >3 → G7 看门狗冻结全部写入
    t4 = s.run_observation(seam_id="F1-3", keyhole_mean_mm=1.2)
    assert t4.status == "DEGRADED"
    assert s.guardian.missed_seams == 4
    assert s.guardian.is_frozen() is True
    assert s.guardian.freeze_reason == "G7_watchdog:detection_lost_over_3_seams"
    assert s.guardian.freeze_evidence.get("missed_seams") == 4
    assert s.archive.count_seams() == 0
    assert any(r.action == "guardian.freeze" for r in s.audit.records())


def test_sa02_unavailable_falls_back_to_threshold_mode(make_system):
    s = make_system("L2")
    s.disable_agent("SA-02")
    t_ok = s.run_observation(seam_id="F2-1", keyhole_mean_mm=1.2)
    assert t_ok.status == "DEGRADED"
    assert t_ok.result["outcome"] == "threshold_mode"
    assert t_ok.result["verdict"] == "OK"
    assert t_ok.path == ["SA-01"]
    msg = s.latest_message("weld.result")
    assert msg.producer == "ORCHESTRATOR(threshold)"
    assert msg.idempotency_key == "weld.result:F2-1"
    assert msg.payload["model_version"] == "THRESHOLD-MODE"
    assert msg.payload["reason"] == "threshold_mode:in_window"

    t_ng = s.run_observation(seam_id="F2-2", keyhole_mean_mm=0.85)
    assert t_ng.status == "DEGRADED"
    assert t_ng.result["verdict"] == "NG"
    assert t_ng.result["weld_result"]["reason"] == "threshold_mode:out_of_window"
    assert s.latest_message("weld.result").payload["model_version"] == "THRESHOLD-MODE"
    # 阈值模式不调参、不写档案判定结论
    assert len(s.archive.judgement_conclusions()) == 0
    assert not any(m.contract == "param.applied" for m in s.messages)


def test_sa03_unavailable_blocks_auto_tuning(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.disable_agent("SA-03")
    t = s.run_observation(seam_id="F3-1", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.status == "DEGRADED"
    assert t.result["outcome"] == "attribution_unavailable_no_tuning"
    assert t.result["degraded"] is True
    assert any("SA-03 不可用" in a for a in t.annotations)
    assert len(s.tasks()) == 1                      # 不触发闭环任务
    assert s.orchestrator.tasks_of("judgement.ng") == []
    assert s.plant.read_params()["speed_m_per_min"] == 3.0
    assert not any(m.contract == "param.applied" for m in s.messages)


def test_sa04_unavailable_keeps_ng_closure_flow(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.disable_agent("SA-04")
    t = s.run_observation(seam_id="F4-1", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.status == "DEGRADED"
    assert t.result["outcome"] == "tuning_unavailable"
    assert t.result["attribution"] is not None
    closure = s.orchestrator.tasks_of("judgement.ng")
    assert len(closure) == 1
    c = closure[0]
    assert c.status == "SUCCEEDED"
    assert c.result["outcome"] == "8D初稿＋抽检加严任务"
    assert c.path == ["SA-03", "SA-06", "SA-05"]
    assert c.result["sampling_plan"] is not None
    assert s.plant.read_params()["speed_m_per_min"] == 3.0


def test_sa06_unavailable_degrades_8d_and_knowledge_qa(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.disable_agent("SA-06")
    t = s.run_observation(seam_id="F6-1", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.status == "SUCCEEDED"
    closure = s.orchestrator.tasks_of("judgement.ng")[0]
    assert closure.status == "DEGRADED"
    assert closure.result["outcome"] == "8D初稿＋抽检加严任务"
    assert closure.result["eight_d_markdown"] is None
    assert closure.result["knowledge_mode_code"] is None
    assert closure.result["sampling_plan"] is not None
    assert any("SA-06 不可用：8D 未成文，转人工编写" in a for a in closure.annotations)

    q = s.submit_knowledge_query("未熔透")
    assert q.status == "DEGRADED"
    assert q.result["outcome"] == "不确定（问答不可用）"
    assert q.result["certain"] is False
    assert q.result["answer"] == "不确定：问答服务暂不可用。"
    assert q.result["citations"] == []
    assert any("SA-06 不可用：知识问答降级" in a for a in q.annotations)


def test_sa08_unavailable_degrades_drift_review(make_system):
    s = make_system("L2")
    s.disable_agent("SA-08")
    t = s.submit_drift_alert(metrics={"reject_rate": 0.12})
    assert t.status == "DEGRADED"
    assert t.path == ["SA-03", "SA-06"]
    assert any("SA-08 不可用" in a for a in t.annotations)
    assert t.result.get("rolled_back_to") is None
    assert t.result.get("outcome") == "阈值调整建议"


def test_write_readback_mismatch_rolls_back(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.plant.mismatch_remaining = 1
    t = s.run_observation(seam_id="W-1", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.status == "SUCCEEDED"
    assert t.result["outcome"] == "不建议调整"
    assert t.result["sa04_outcome"] == "no_action"
    assert t.result["reason"] == "readback_mismatch_rolled_back"
    assert t.result.get("rolled_back") is True
    assert s.plant.read_params()["speed_m_per_min"] == 3.0
    assert not any(m.contract == "param.applied" for m in s.messages)


def test_write_timeout_rolls_back_and_keeps_plant_unchanged(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.tool("parameter_write").delay_ms = 600.0
    t = s.run_observation(seam_id="W-2", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.result["sa04_outcome"] == "no_action"
    assert t.result["reason"] == "write_timeout_rollback_failed"
    assert t.result.get("rolled_back") is False
    assert s.plant.read_params()["speed_m_per_min"] == 3.0
    inv = s.tools.invocations_for("parameter_write")[-1]
    assert inv["ok"] is False
    assert "WriteTimeoutError" in inv["error"]
    assert not any(m.contract == "param.applied" for m in s.messages)


def test_readback_unsupported_degrades_to_suggestion(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.plant.readback_unsupported = True
    t = s.run_observation(seam_id="W-3", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.status == "DEGRADED"
    assert t.result["outcome"] == "param.suggest"
    assert t.result["sa04_outcome"] == "suggested"
    assert t.result["reason"] == "readback_unsupported"
    assert any("回读不支持" in a for a in t.annotations)
    assert [m.contract for m in t.messages] == ["weld.result", "param.suggest"]
    assert s.plant.read_params()["speed_m_per_min"] == 3.0


def test_app_bus_offline_blocks_parameter_write(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.set_app_bus_offline(True)
    t = s.run_observation(seam_id="W-4", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.result["sa04_outcome"] == "no_action"
    assert t.result["reason"] == "bus_unavailable"
    assert "SA-07" in t.path
    assert s.plant.read_params()["speed_m_per_min"] == 3.0
    assert not any(m.contract == "param.applied" for m in s.messages)


def test_event_bus_offline_buffers_then_restores_and_delivers(make_system):
    s = make_system("L2")
    s.set_bus_offline(True)
    r = s.run_observation(seam_id="W-5", keyhole_mean_mm=1.2)
    assert r is None
    assert len(s.tasks()) == 0
    assert s.world.event_bus.pending_count() == 1
    delivered = s.restore_bus()
    assert delivered == 2                            # 事件 + 消息订阅各一次投递
    tasks = s.tasks()
    assert len(tasks) == 1
    assert tasks[0].event_type == "weld.result"
    assert tasks[0].status == "SUCCEEDED"
    assert tasks[0].result["outcome"] == "不建议调整"
    assert s.world.event_bus.pending_count() == 0


def test_sa06_cannot_override_sa03_attribution_verdict(make_system):
    s = make_system("L2")
    tok = _grant(s)
    t = s.run_observation(seam_id="W-6", keyhole_mean_mm=0.85, auth_token=tok)
    attr = t.result["attribution"]
    assert attr["category"] == "parameter"
    with pytest.raises(ConclusionOverrideError):
        s.agents["SA-06"].finalize_8d(dict(attr), seam_id="W-6", override_verdict="参数原因")


def test_signal_loss_and_missing_keyhole_reject_to_manual(make_system):
    s = make_system("L2")
    t1 = s.run_observation(seam_id="RJ-1", signal_loss_ratio=0.3, keyhole_mean_mm=1.2)
    assert t1.status == "SUCCEEDED"
    assert t1.result["outcome"] == "拒判转人工"
    assert t1.result["verdict"] == "REJECT"
    assert t1.result["reason"] == "signal_loss_above_20pct"
    assert t1.path == ["SA-01", "SA-02"]
    assert t1.result["weld_result"]["disposition"] == "自动判定"
    assert s.latest_message("weld.result").payload["verdict"] == "REJECT"

    t2 = s.run_observation(seam_id="RJ-2", missing_keyhole=True, keyhole_mean_mm=1.2)
    assert t2.status == "SUCCEEDED"
    assert t2.result["outcome"] == "拒判转人工"
    assert t2.result["verdict"] == "REJECT"
    assert t2.result["reason"] == "perception_rejected"
    assert t2.result["weld_result"]["confidence"] == 0.0
    assert s.orchestrator.tasks_of("judgement.ng") == []
    assert not any(m.contract == "param.applied" for m in s.messages)
