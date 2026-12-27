"""端到端集成：五类事件全链路（单缝判定/异常闭环/漂移复核/标定复评/知识问答）与批量优先级。"""
from __future__ import annotations

import pytest

from wonsor_mas.agents.sa01_perception import SA01Perception
from wonsor_mas.runtime.bootstrap import default_bundle
from wonsor_mas.runtime.observation import make_observation


def _long_token(system, *, seam_id: str | None = None):
    return system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0, seam_id=seam_id,
    )


# --------------------------------------------------------------------------- OK 缝
def test_ok_seam_end_to_end(system):
    t = system.run_observation(seam_id="S-OK-1", keyhole_mean_mm=1.2)
    assert t is not None
    assert t.status == "SUCCEEDED"
    assert t.result["outcome"] == "不建议调整"
    assert t.result["sa04_outcome"] == "no_action"
    assert t.result["reason"] == "in_window_ok"
    assert t.result["verdict"] == "OK"
    assert list(t.path) == ["SA-01", "SA-02", "SA-04"]
    assert t.annotations == []
    assert system.latest_message("param.applied") is None

    weld = system.latest_message("weld.result")
    assert weld is not None
    assert weld.producer == "SA-02"
    assert weld.seam_id == "S-OK-1"
    assert weld.payload["verdict"] == "OK"
    assert weld.payload["model_version"] == "M-20261217-01"
    assert weld.payload["penetration_mm"] > 1.0
    assert system.archive.count_seams() == 1
    snap = system.snapshot()
    assert snap["audit_integrity"] is True
    assert snap["frozen"] is False
    assert snap["archive_seams"] == 1


# --------------------------------------------------------------------------- L1：只建议转人工确认
def test_l1_ng_suggests_and_queues_without_write(system_l1):
    t = system_l1.run_observation(seam_id="S-NG-L1", keyhole_mean_mm=0.85)
    assert t is not None
    assert t.status == "SUCCEEDED"
    assert t.result["outcome"] == "排队待人工确认"
    assert t.result["sa04_outcome"] == "queued"
    assert t.result["reason"] == "auth_required:manual_confirm_queue"
    assert t.result["attribution"]["category"] == "parameter"
    assert list(t.path) == ["SA-01", "SA-02", "SA-03", "SA-04", "SA-07"]
    assert t.annotations == ["G6 双签缺失/无效，已转人工确认队列（不执行写入）"]

    suggest = system_l1.latest_message("param.suggest")
    assert suggest is not None
    assert suggest.producer == "SA-04"
    assert suggest.seam_id == "S-NG-L1"
    assert suggest.payload["reason"] == "auth_required:manual_confirm_queue"
    assert suggest.payload["params"]["speed_m_per_min"] == 2.94
    assert suggest.payload["changes"]["speed_m_per_min"]["delta"] == pytest.approx(-0.06)
    assert system_l1.latest_message("param.applied") is None
    assert system_l1.plant.read_params()["speed_m_per_min"] == 3.0

    decisions = system_l1.audit.query(action="gates.decision")
    assert len(decisions) >= 1
    assert all(d.detail["allowed"] is False for d in decisions)
    assert all(d.detail["decision"] == "QUEUE" for d in decisions)
    assert all(d.detail["reason"] == "auth_required:manual_confirm_queue" for d in decisions)
    assert all(len(d.detail["gates"]) == 6 for d in decisions)

    closure = next(x for x in system_l1.tasks() if x.event_type == "judgement.ng")
    assert closure.status == "DEGRADED"
    assert closure.result["outcome"] == "8D初稿＋抽检加严任务"
    assert closure.result["sampling_plan"] is None
    assert any("SA-05" in a for a in closure.annotations)


# --------------------------------------------------------------------------- L2：调参写入 + 下一缝验证
def test_l2_ng_applies_tunes_and_verifies_next_seam(make_system):
    s = make_system("L2")
    token = _long_token(s, seam_id="S-NG-1")
    t = s.run_observation(seam_id="S-NG-1", keyhole_mean_mm=0.85, auth_token=token)
    assert t is not None
    assert t.status == "SUCCEEDED"
    assert t.result["outcome"] == "param.applied"
    assert t.result["sa04_outcome"] == "applied"
    assert t.result["reason"] == "all_gates_passed"
    assert t.result["change_seq"] == 1
    assert list(t.path) == ["SA-01", "SA-02", "SA-03", "SA-04", "SA-07"]
    assert s.plant.read_params()["speed_m_per_min"] == 2.94

    applied = s.latest_message("param.applied")
    assert applied is not None
    assert applied.producer == "SA-04"
    assert applied.seam_id == "S-NG-1"
    assert applied.idempotency_key == "param.applied:S-NG-1:1"
    assert applied.payload["readback_ok"] is True
    assert applied.payload["readback_status_code"] == "OK"
    assert applied.payload["dimension"] == "speed_m_per_min"
    assert applied.payload["params"]["speed_m_per_min"] == 2.94

    decisions = s.audit.query(action="gates.decision")
    assert len(decisions) == 1
    assert decisions[0].detail["allowed"] is True
    assert decisions[0].detail["decision"] == "APPLY"
    assert len(decisions[0].detail["gates"]) == 7

    closure = next(x for x in s.tasks() if x.event_type == "judgement.ng")
    assert closure.status == "SUCCEEDED"
    assert closure.result["outcome"] == "8D初稿＋抽检加严任务"
    assert closure.result["attribution_category"] == "parameter"
    assert closure.result["knowledge_mode_code"] == "FM-8D-S-NG-1"
    assert closure.result["knowledge_written"] is True
    assert "未熔透" in closure.result["eight_d_markdown"]
    plan = closure.result["sampling_plan"]
    assert plan["action"] == "抽检加严"
    assert plan["trigger_seam_id"] == "S-NG-1"
    assert plan["extra_tests"] == 10 and plan["daily_tests"] == 50
    assert list(closure.path)[:2] == ["SA-03", "SA-06"]

    # 下一缝触发 verify.done（验证上一缝调参收敛）
    t2 = s.run_observation(seam_id="S-OK-2", keyhole_mean_mm=1.2)
    assert t2.status == "SUCCEEDED"
    assert t2.result["outcome"] == "不建议调整"
    verify = s.latest_message("verify.done")
    assert verify is not None
    assert verify.producer == "SA-04"
    assert verify.seam_id == "S-NG-1"
    assert verify.idempotency_key == "verify.done:S-NG-1:1"
    assert verify.payload["converged"] is True
    assert verify.payload["recommendation"] == "保留"
    assert verify.payload["predicted_mm"] > 1.0
    assert verify.payload["measured_mm"] > 1.0
    assert s.latest_message("verify.done").payload["seam_id"] == "S-NG-1"


# --------------------------------------------------------------------------- 知识问答
def test_knowledge_query_certain_and_uncertain(system):
    t = system.submit_knowledge_query("未熔透 熔深不足")
    assert t is not None
    assert t.status == "SUCCEEDED"
    assert t.result["outcome"] == "带出处回答"
    assert t.result["certain"] is True
    assert "FM-001" in t.result["answer"]
    assert "工艺卡 5.4" in t.result["answer"]
    cites = t.result["citations"]
    assert len(cites) >= 1
    assert cites[0]["mode_code"] == "FM-001"
    assert cites[0]["source"] == "failure_mode_library"
    assert cites[0]["clause_ref"] == "工艺卡 5.4"
    assert list(t.path) == ["SA-06"]

    t2 = system.submit_knowledge_query("外星人焊接")
    assert t2.status == "SUCCEEDED"
    assert t2.result["outcome"] == "不确定"
    assert t2.result["certain"] is False
    assert t2.result["answer"] == "不确定：知识库中未找到可引用出处。"
    assert t2.result["citations"] == []


# --------------------------------------------------------------------------- 漂移复核
def test_drift_alert_threshold_adjust_and_high_severity(system):
    d = system.submit_drift_alert(metrics={"reject_rate": 0.2})
    assert d is not None
    assert d.status == "SUCCEEDED"
    assert d.result["outcome"] == "阈值调整建议"
    assert list(d.path) == ["SA-08", "SA-03", "SA-06"]
    alert = d.result["alert"]
    assert alert["metric"] == "reject_rate"
    assert alert["value"] == 0.2 and alert["threshold"] == 0.15
    assert alert["severity"] == "medium"
    assert d.result["rolled_back_to"] is None
    assert d.result["eight_d_markdown"]
    assert system.models.active_version() == "M-20261217-01"

    d2 = system.submit_drift_alert(alert={
        "alert_id": "AL-1", "metric": "bias_mm", "value": 0.2, "threshold": 0.1,
        "severity": "high", "model_version": "M-20261217-01",
    })
    assert d2.status == "SUCCEEDED"
    assert d2.result["outcome"] == "退回重标定"
    assert d2.result["rolled_back_to"] is None
    assert d2.result["analysis"]["recommendation"] == "rollback"
    assert d2.result["analysis"]["rollback_requested"] is False
    assert system.models.active_version() == "M-20261217-01"


def test_drift_high_severity_rolls_back_to_previous_retained(make_system):
    s = make_system("L2")
    s.models.publish(default_bundle(version="M-20261217-02"), writer="SA-05")
    s.models.activate("M-20261217-02", writer="SA-08", reason="test")
    assert s.models.active_version() == "M-20261217-02"
    assert s.models.previous_retained_version() == "M-20261217-01"

    d = s.submit_drift_alert(alert={
        "alert_id": "AL-2", "metric": "bias_mm", "value": 0.2, "threshold": 0.1,
        "severity": "high", "model_version": "M-20261217-02",
    })
    assert d.status == "SUCCEEDED"
    assert d.result["outcome"] == "退回重标定"
    assert d.result["rolled_back_to"] == "M-20261217-01"
    assert any("回滚优先：已回滚至 M-20261217-01" in n for n in d.notes)
    assert s.models.active_version() == "M-20261217-01"
    assert s.models.status("M-20261217-02") == "rolled_back"
    assert s.models.pending_rollback is None


# --------------------------------------------------------------------------- 标定完成回标
def _shadow_sample(system, seam_id: str = "S-CAL-1") -> dict:
    obs = make_observation(seam_id=seam_id, keyhole_mean_mm=1.2)
    per = SA01Perception(system.world).handle({"observation": obs}, {"trace_key": "CAL-SAMPLE"})
    assert per.status == "ok"
    return {
        "features": {**per.outputs["features"], "sensor_health": 1.0},
        "params": obs["params"], "thickness_mm": 1.5,
        "window_mm": [1.0, 1.8], "measured_mm": 1.2, "verdict": "OK",
    }


def test_calibration_done_promotes_to_gray(make_system):
    s = make_system("L2")
    sample = _shadow_sample(s)
    t = s.submit_calibration_done(
        calibration={
            "calibration_id": "CAL-1", "material": "aluminum", "thickness_mm": 1.5,
            "joint_type": "butt", "sample_count": 320, "model_version": "M-20261217-02",
            "bias_mm": 0.0, "metrics": {"mae_mm": 0.08, "agreement": 0.94},
        },
        candidate_bundle=default_bundle(version="M-20261217-02", bias_mm=0.0),
        evaluation_samples=[sample],
    )
    assert t is not None
    assert t.status == "SUCCEEDED"
    assert t.result["outcome"] == "进入灰度"
    assert list(t.path) == ["SA-05", "SA-08", "SA-02"]
    vd = t.result["version_decision"]
    assert vd["decision"] == "进入灰度"
    assert vd["metrics_ok"] is True
    assert vd["reason"] == "MAE=0.08≤0.15, 一致率=0.94≥0.9, 样本量=320≥300"
    shadow = t.result["shadow"]
    assert shadow["evaluated"] == 1
    assert shadow["mae_mm"] < 0.15
    assert shadow["agreement"] == 1.0
    assert shadow["recommendation"] == "进入灰度"

    msg = s.latest_message("calibration.done")
    assert msg is not None
    assert msg.producer == "SA-05"
    assert msg.idempotency_key == "calibration.done:CAL-1"
    assert msg.payload["model_version"] == "M-20261217-02"
    assert msg.payload["sample_count"] == 320

    assert s.models.status("M-20261217-02") == "shadow"
    assert s.models.get("M-20261217-02")["gray"] is True
    assert s.models.active_version() == "M-20261217-01"
    assert len(s.audit.query(action="model.version_decision")) == 1


def test_calibration_done_bad_metrics_keeps_active(make_system):
    s = make_system("L2")
    sample = _shadow_sample(s, seam_id="S-CAL-2")
    t = s.submit_calibration_done(
        calibration={
            "calibration_id": "CAL-2", "sample_count": 120, "model_version": "M-20261217-03",
            "metrics": {"mae_mm": 0.25, "agreement": 0.80},
        },
        candidate_bundle=default_bundle(version="M-20261217-03"),
        evaluation_samples=[sample],
    )
    assert t.status == "SUCCEEDED"
    assert t.result["outcome"] == "维持现役"
    vd = t.result["version_decision"]
    assert vd["metrics_ok"] is False
    assert vd["reason"].startswith("未达灰度门槛")
    assert s.models.status("M-20261217-03") == "retired"
    assert s.models.active_version() == "M-20261217-01"
    assert s.latest_message("calibration.done") is not None


# --------------------------------------------------------------------------- 批量优先级
def test_batch_submission_priority_order_e2e(system):
    obs = make_observation(seam_id="S-BATCH-1", keyhole_mean_mm=1.2)
    tasks = system.orchestrator.submit_batch([
        ("knowledge.query", {"query": "未熔透 熔深不足", "requester": "operator"}),
        ("drift.alert", {"metrics": {"reject_rate": 0.2}}),
        ("weld.result", {"observation": obs}),
    ], source="api")
    assert [t.event_type for t in tasks] == ["weld.result", "knowledge.query", "drift.alert"]
    assert [t.priority for t in tasks] == [0, 2, 2]
    assert all(t.status == "SUCCEEDED" for t in tasks)
    assert tasks[0].result["outcome"] == "不建议调整"
    assert tasks[1].result["outcome"] == "带出处回答"
    assert tasks[2].result["outcome"] == "阈值调整建议"
