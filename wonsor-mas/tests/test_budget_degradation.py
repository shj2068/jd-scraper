"""验收六：预算与降级 —— 表 4-4 六类预算账本、超限中止并标注降级、事件级预算覆盖、正常任务不超限。"""
from __future__ import annotations

import pytest

from wonsor_mas.core.budget import BUDGET_SPECS, Budget
from wonsor_mas.core.errors import BudgetExceeded

EXPECTED_SPECS = {
    "单缝判定": (200.0, 0, 30.0, False),
    "缝间自适应": (5_000.0, 0, 50.0, False),
    "归因诊断": (480_000.0, 6, 20.0, True),
    "8D成文": (600_000.0, 4, 10.0, True),
    "批次探索排程": (1_800_000.0, 2, 0.0, False),
    "知识问答": (20_000.0, 2, 0.0, True),
}


def _grant(system):
    return system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )


def test_budget_specs_match_table_4_4():
    assert set(BUDGET_SPECS) == set(EXPECTED_SPECS)
    for name, (lat, calls, comp, tools) in EXPECTED_SPECS.items():
        spec = BUDGET_SPECS[name]
        assert spec.max_latency_ms == lat, name
        assert spec.max_model_calls == calls, name
        assert spec.max_compute_pct == comp, name
        assert spec.count_tools_against_calls is tools, name


def test_budget_unit_charging_and_exceeded():
    b = Budget("单缝判定")
    b.charge_call("tool", note="simulation_preview")       # 工具调用不计入该规格
    assert b.usage.calls == 0
    with pytest.raises(BudgetExceeded) as ei:
        b.charge_call("model", note="x")
    assert (ei.value.spec_name, ei.value.reason, ei.value.used, ei.value.limit) == ("单缝判定", "model_calls", 1, 0)

    b2 = Budget("归因诊断")
    for _ in range(6):
        b2.charge_call("tool")
    assert b2.usage.calls == 6
    with pytest.raises(BudgetExceeded) as ei2:
        b2.charge_call("tool")
    assert (ei2.value.spec_name, ei2.value.reason, ei2.value.used, ei2.value.limit) == ("归因诊断", "tool_calls", 7, 6)

    b3 = Budget("缝间自适应")
    b3.charge_latency(4000)
    with pytest.raises(BudgetExceeded) as ei3:
        b3.charge_latency(1001)
    assert (ei3.value.reason, ei3.value.used, ei3.value.limit) == ("latency", 5001.0, 5000.0)

    b4 = Budget("单缝判定")
    with pytest.raises(BudgetExceeded) as ei4:
        b4.observe_compute(40.0)
    assert (ei4.value.reason, ei4.value.used, ei4.value.limit) == ("compute", 40.0, 30.0)

    # 批次探索排程算力上限 0 → 观测项不触发中止
    b5 = Budget("批次探索排程")
    b5.observe_compute(99.0)
    assert b5.usage.compute_peak_pct == 99.0


def test_latency_budget_override_aborts_and_annotates(make_system):
    s = make_system("L2")
    s.set_budget_override("单缝判定", {"max_latency_ms": 5.0})
    t = s.run_observation(seam_id="BO-1", keyhole_mean_mm=1.2)
    assert t.status == "ABORTED"
    assert t.degraded is True
    assert t.result["outcome"] == "budget_aborted"
    assert t.result["degraded"] is True
    assert t.result["fallback"] == "规则结果/人工处理"
    assert t.annotations and "预算超限中止（单缝判定:latency，used=8.0, limit=5.0）" in t.annotations[0]
    assert "回落规则结果并标注降级" in t.annotations[0]
    assert any(r.action == "budget.exceeded" for r in s.audit.records())
    rec = next(r for r in s.audit.records() if r.action == "budget.exceeded")
    assert rec.detail["spec"] == "单缝判定" and rec.detail["reason"] == "latency"
    assert rec.detail["used"] == 8.0 and rec.detail["limit"] == 5.0


def test_compute_budget_override_aborts_at_sa02(make_system):
    s = make_system("L2")
    s.set_budget_override("单缝判定", {"max_compute_pct": 10.0})
    t = s.run_observation(seam_id="BO-2", keyhole_mean_mm=1.2)
    assert t.status == "ABORTED"
    assert t.result["outcome"] == "budget_aborted"
    assert "单缝判定:compute" in t.annotations[0]
    assert t.path == ["SA-01"]                     # SA-02 算力 20% 超 10% 上限被中止
    assert not any(m.contract == "weld.result" for m in s.messages)


def test_model_call_budget_override_aborts_attribution(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.set_budget_override("归因诊断", {"max_model_calls": 0})
    t = s.run_observation(seam_id="BO-3", keyhole_mean_mm=0.85, auth_token=tok)
    assert t.status == "ABORTED"
    assert t.result["outcome"] == "budget_aborted"
    assert "归因诊断:model_calls" in t.annotations[0]
    assert "used=1, limit=0" in t.annotations[0]
    assert t.path == ["SA-01", "SA-02", "SA-03"]
    assert s.orchestrator.tasks_of("judgement.ng") == []


def test_8d_budget_override_aborts_only_closure_task(make_system):
    s = make_system("L2")
    tok = _grant(s)
    s.set_budget_override("8D成文", {"max_model_calls": 0})
    s.run_observation(seam_id="BO-4", keyhole_mean_mm=0.85, auth_token=tok)
    weld_task = s.orchestrator.tasks_of("weld.result")[0]
    closure = s.orchestrator.tasks_of("judgement.ng")[0]
    assert weld_task.status == "SUCCEEDED"
    assert weld_task.result["outcome"] == "param.applied"
    assert closure.status == "ABORTED"
    assert closure.result["outcome"] == "budget_aborted"
    assert "8D成文:model_calls" in closure.annotations[0]
    assert closure.path == ["SA-03", "SA-06"]


def test_per_event_budget_override_does_not_leak(make_system):
    s = make_system("L2")
    t = s.run_observation(
        seam_id="BO-5", keyhole_mean_mm=1.2,
        budget_overrides={"单缝判定": {"max_latency_ms": 5.0}},
    )
    assert t.status == "ABORTED"
    t2 = s.run_observation(seam_id="BO-6", keyhole_mean_mm=1.2)
    assert t2.status == "SUCCEEDED"
    assert t2.result["outcome"] == "不建议调整"
    snap = t2.budget_snapshots["单缝判定"]
    assert snap["latency_limit_ms"] == 200.0


def test_normal_task_budget_snapshots_within_limits(make_system):
    s = make_system("L2")
    tok = _grant(s)
    ok = s.run_observation(seam_id="BG-1", keyhole_mean_mm=1.2)
    assert ok.status == "SUCCEEDED"
    for name, snap in ok.budget_snapshots.items():
        assert snap["latency_ms"] <= snap["latency_limit_ms"], name
        assert snap["calls"] <= snap["calls_limit"], name
        assert snap["compute_peak_pct"] <= snap["compute_limit_pct"], name
    judge = ok.budget_snapshots["单缝判定"]
    assert judge["calls"] == 0 and judge["latency_ms"] == 43.0     # SA-01 8ms + SA-02 35ms
    tune = ok.budget_snapshots["缝间自适应"]
    assert tune["calls"] == 0 and tune["latency_ms"] == 400.0      # SA-04 缝间节拍

    ng = s.run_observation(seam_id="BG-2", keyhole_mean_mm=0.85, auth_token=tok)
    assert ng.status == "SUCCEEDED"
    attribution_budget = ng.budget_snapshots["归因诊断"]
    assert attribution_budget["calls"] <= attribution_budget["calls_limit"]
    assert attribution_budget["latency_ms"] <= attribution_budget["latency_limit_ms"]
    closure = s.orchestrator.tasks_of("judgement.ng")[0]
    assert closure.status == "SUCCEEDED"
    eightd = closure.budget_snapshots["8D成文"]
    assert eightd["calls"] <= eightd["calls_limit"] <= 4
    assert eightd["latency_ms"] <= eightd["latency_limit_ms"]
