"""红线 R-1/R-2/R-3、看门狗 G7 与确定性冲突仲裁（can_tune / reconcile / 探索配额）。"""
from __future__ import annotations

import pytest

from wonsor_mas.bus.app_bus import WriteOutcome
from wonsor_mas.core.errors import (
    ApprovalError,
    ConclusionOverrideError,
    PermissionDeniedError,
    ToolPermissionDenied,
)
from wonsor_mas.governance.redlines import (
    BIAS_LIMIT_MM,
    CUMULATIVE_OFFSET_LIMIT_PCT,
    OFFLINE_ONLY_AGENTS,
    assert_offline_evolution,
    bias_exceeded,
    check_redlines_on_result,
    cumulative_exceeded,
    cumulative_offsets,
)
from wonsor_mas.orchestrator.conflicts import (
    can_tune,
    reconcile_report,
    resolve_exploration_priority,
    serialize_write,
)


# --------------------------------------------------------------------------- R-1
def test_redline_r1_offline_evolution_guard():
    assert OFFLINE_ONLY_AGENTS == frozenset({"SA-05"})
    for action in ("parameter_write", "write_line", "apply_params", "plc_write"):
        with pytest.raises(PermissionDeniedError) as ei:
            assert_offline_evolution("SA-05", action)
        msg = str(ei.value)
        assert "红线一" in msg and "SA-05" in msg and action in msg
    assert assert_offline_evolution("SA-04", "parameter_write") is None
    assert assert_offline_evolution("SA-07", "apply_params") is None
    assert assert_offline_evolution("SA-05", "shadow_evaluate") is None


def test_tool_registry_denies_sa05_line_write(system):
    before = len(system.tools.invocations_for("parameter_write"))
    with pytest.raises(ToolPermissionDenied) as ei:
        system.tools.invoke("parameter_write", "SA-05", {"params": {"power_kw": 3.05}})
    assert "SA-05" in str(ei.value) and "parameter_write" in str(ei.value)
    denied = system.audit.query(action="tool.invoke.denied")
    assert len(denied) == 1
    rec = denied[0]
    assert rec.actor == "SA-05"
    assert rec.detail["tool_name"] == "parameter_write"
    assert rec.detail["reason"] == "caller_not_allowed"
    assert len(system.tools.invocations_for("parameter_write")) == before


# --------------------------------------------------------------------------- R-2
def test_r2_bias_exceeded_freezes_closed_loop(system):
    token = system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )
    freezes = system.guardian.observe_result({"bias_mm": 0.2, "confidence": 0.95, "seam_id": "S-R2"})
    assert len(freezes) == 1
    assert "红线二" in freezes[0]
    assert "0.200mm" in freezes[0] and "0.1mm" in freezes[0]
    g = system.guardian
    assert g.is_frozen() is True
    assert g.freeze_reason == "R-2_bias_exceeded"
    assert g.freeze_evidence["bias_mm"] == 0.2
    assert g.watchdog_state().frozen is True
    freeze_recs = system.audit.query(action="guardian.freeze")
    assert len(freeze_recs) == 1
    assert freeze_recs[0].detail["reason"] == "R-2_bias_exceeded"

    t = system.run_observation(seam_id="S-R2", keyhole_mean_mm=0.85, auth_token=token)
    assert t is not None
    assert t.result["outcome"] == "不建议调整"
    assert t.result["sa04_outcome"] == "no_action"
    assert t.result["reason"] == "guardian_frozen:R-2_bias_exceeded"
    params = system.plant.read_params()
    assert params["power_kw"] == 3.0 and params["speed_m_per_min"] == 3.0
    assert system.latest_message("param.applied") is None


# --------------------------------------------------------------------------- R-3
def test_r3_cumulative_offset_freezes_until_manual_reset(system):
    baseline = {"power_kw": 3.0, "speed_m_per_min": 3.0, "gas_flow_lpm": 18.0}
    effective = {"power_kw": 3.25, "speed_m_per_min": 3.0, "gas_flow_lpm": 18.0}
    offs = system.guardian.note_applied("S-R3", effective, baseline)
    assert offs["power_kw"] == pytest.approx(8.3333, abs=1e-3)
    assert offs["speed_m_per_min"] == 0.0 and offs["gas_flow_lpm"] == 0.0
    assert system.guardian.is_frozen() is True
    assert system.guardian.freeze_reason == "cumulative_offset_8pct:power_kw:8.33%"
    assert system.guardian.freeze_evidence["seam_id"] == "S-R3"
    tracking = system.audit.query(action="guardian.applied_tracking")
    assert len(tracking) == 1 and tracking[0].detail["seam_id"] == "S-R3"

    with pytest.raises(ApprovalError):
        system.guardian.manual_reset("")
    system.manual_reset("张工", note="金相复核后人工复位")
    assert system.guardian.is_frozen() is False
    assert system.guardian.freeze_reason == ""
    reset_recs = system.audit.query(action="guardian.manual_reset")
    assert len(reset_recs) == 1
    assert reset_recs[0].detail == {"approver": "张工", "note": "金相复核后人工复位"}

    token = system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )
    t = system.run_observation(seam_id="S-R3B", keyhole_mean_mm=0.85, auth_token=token)
    assert t.result["outcome"] == "param.applied"
    assert t.result["sa04_outcome"] == "applied"


def test_redline_helpers_thresholds():
    assert BIAS_LIMIT_MM == 0.1 and CUMULATIVE_OFFSET_LIMIT_PCT == 8.0
    assert bias_exceeded(0.1) is False
    assert bias_exceeded(0.1001) is True
    assert bias_exceeded(-0.2) is True
    assert bias_exceeded(None) is False
    assert cumulative_exceeded(7.99) is False
    assert cumulative_exceeded(8.0) is True
    assert cumulative_exceeded(-8.0) is True
    assert cumulative_exceeded(None) is False
    base = {"power_kw": 3.0, "speed_m_per_min": 3.0, "defocus_mm": 0.0, "gas_flow_lpm": 18.0}
    offs = cumulative_offsets(
        {"power_kw": 3.3, "speed_m_per_min": 2.91, "defocus_mm": 0.3, "gas_flow_lpm": 18.9}, base,
    )
    assert offs["power_kw"] == pytest.approx(10.0)
    assert offs["speed_m_per_min"] == pytest.approx(-3.0)
    assert offs["gas_flow_lpm"] == pytest.approx(5.0)
    assert offs["defocus_mm"] == pytest.approx(0.3)
    assert check_redlines_on_result(0.05) == []
    hits = check_redlines_on_result(0.2)
    assert len(hits) == 1 and "红线二" in hits[0]


# --------------------------------------------------------------------------- G7 看门狗
def test_watchdog_confidence_declining_freezes(make_system):
    s = make_system("L2")
    g = s.guardian
    assert g.observe_result({"bias_mm": 0.0, "confidence": 0.95, "seam_id": "C-1"}) == []
    assert g.observe_result({"bias_mm": 0.0, "confidence": 0.92, "seam_id": "C-2"}) == []
    assert g.is_frozen() is False
    freezes = g.observe_result({"bias_mm": 0.0, "confidence": 0.88, "seam_id": "C-3"})
    assert freezes == ["G7_watchdog:confidence_declining"]
    assert g.is_frozen() is True
    assert g.freeze_reason == "G7_watchdog:confidence_declining"
    assert g.freeze_evidence["history"] == [0.95, 0.92, 0.88]
    st = g.watchdog_state()
    assert st.frozen is True and st.confidence_declining is True
    assert st.reason == "G7_watchdog:confidence_declining"


def test_watchdog_confidence_not_strictly_declining_does_not_freeze(make_system):
    s = make_system("L2")
    g = s.guardian
    for conf in (0.80, 0.90, 0.90, 0.85, 0.85):
        assert g.observe_result({"bias_mm": 0.0, "confidence": conf, "seam_id": f"N-{conf}"}) == []
    assert g.is_frozen() is False
    assert g.watchdog_state().confidence_declining is False


def test_watchdog_missed_seams_over_three_freezes(make_system):
    s = make_system("L2")
    g = s.guardian
    for _ in range(3):
        g.on_missed_seam()
    assert g.is_frozen() is False
    assert g.watchdog_state().missed_seams == 3
    assert g.observe_result({"bias_mm": 0.0, "confidence": 0.95, "seam_id": "M-OK"}) == []
    assert g.missed_seams == 0
    for _ in range(4):
        g.on_missed_seam()
    assert g.is_frozen() is True
    assert g.freeze_reason == "G7_watchdog:detection_lost_over_3_seams"
    st = g.watchdog_state()
    assert st.frozen is True and st.missed_seams == 4
    assert st.reason == "G7_watchdog:detection_lost_over_3_seams"
    recs = s.audit.query(action="guardian.freeze")
    assert len(recs) == 1
    assert recs[0].detail["reason"] == "G7_watchdog:detection_lost_over_3_seams"


# --------------------------------------------------------------------------- 仲裁
def test_can_tune_deterministic_rules():
    assert can_tune(None) == (True, "")
    assert can_tune(
        {"category": "parameter", "is_parameter": True, "detection_untrusted": False}
    ) == (True, "")
    assert can_tune(
        {"category": "detection", "is_parameter": False, "detection_untrusted": True}
    ) == (False, "detection_untrusted")
    assert can_tune(
        {"category": "detection", "is_parameter": True, "detection_untrusted": False}
    ) == (False, "detection_untrusted")
    assert can_tune(
        {"category": "parameter", "is_parameter": True, "detection_untrusted": True}
    ) == (False, "detection_untrusted")
    assert can_tune(
        {"category": "equipment", "is_parameter": False, "detection_untrusted": False}
    ) == (False, "non_parameter_cause:equipment")
    assert can_tune({"category": "incoming_material", "is_parameter": False}) == (
        False, "non_parameter_cause:incoming_material",
    )
    assert can_tune({"category": "unattributable", "is_parameter": False}) == (
        False, "non_parameter_cause:unattributable",
    )


def test_equipment_cause_blocks_tuning_end_to_end(make_system):
    s = make_system("L2")
    token = s.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )
    t = s.run_observation(
        seam_id="S-EQ", keyhole_mean_mm=0.85, equipment_state="gas_flow_low", auth_token=token,
    )
    assert t is not None
    att = t.result["attribution"]
    assert att["category"] == "equipment"
    assert att["is_parameter"] is False
    assert att["detection_untrusted"] is False
    assert t.result["outcome"] == "不建议调整"
    assert t.result["sa04_outcome"] == "no_action"
    assert t.result["reason"] == "non_parameter_cause:equipment"
    params = s.plant.read_params()
    assert params["power_kw"] == 3.0 and params["speed_m_per_min"] == 3.0
    assert s.latest_message("param.applied") is None


def test_reconcile_report_forbids_verdict_override():
    assert reconcile_report(None, "OK") is None
    assert reconcile_report({"verdict": "参数原因"}, "参数原因") is None
    assert reconcile_report({"verdict": "参数原因"}, None) is None
    assert reconcile_report({"category": "parameter"}, None) is None
    with pytest.raises(ConclusionOverrideError) as ei:
        reconcile_report({"verdict": "参数原因"}, "设备原因")
    msg = str(ei.value)
    assert "参数原因" in msg and "设备原因" in msg


def test_exploration_priority_quota_and_windows():
    windows = [
        {"window_id": "W-PEAK", "kind": "production_peak", "capacity": 30},
        {"window_id": "W-SHIFT", "kind": "shift_change", "capacity": 5},
        {"window_id": "W-FIRST", "kind": "first_piece", "capacity": 10},
        {"window_id": "W-STOP", "kind": "planned_shutdown", "capacity": 20},
    ]
    res = resolve_exploration_priority(windows, 100)
    assert res["quota"] == 0.15
    assert res["total_tests"] == 100
    assert res["exploration_tests"] == 15
    assert res["exploration_ratio"] == 0.15
    assert res["needs_review"] is True and res["needs_double_sign"] is True
    assert res["focus"] == {}
    sched = {e["window_id"]: e for e in res["scheduled"]}
    assert list(sched) == ["W-SHIFT", "W-FIRST"]
    assert sched["W-SHIFT"]["tests"] == 5 and sched["W-FIRST"]["tests"] == 10
    for e in res["scheduled"]:
        assert e["purpose"] == "exploration"
        assert e["confirm_required"] is True
    assert sum(e["tests"] for e in res["scheduled"]) == res["exploration_tests"]
    queued = {e["window_id"]: e for e in res["queued"]}
    assert queued["W-PEAK"]["reason"] == "production_peak_queued"
    assert queued["W-PEAK"]["tests"] == 30
    assert queued["W-STOP"]["reason"] == "quota_exhausted"
    assert queued["W-STOP"]["tests"] == 20

    res_small = resolve_exploration_priority(windows, 10, focus={"target": "porosity"})
    assert res_small["exploration_tests"] == 1
    assert res_small["scheduled"] == [{
        "window_id": "W-SHIFT", "kind": "shift_change", "capacity": 5,
        "tests": 1, "purpose": "exploration", "confirm_required": True,
    }]
    assert res_small["exploration_ratio"] <= res_small["quota"]
    assert res_small["focus"] == {"target": "porosity"}
    assert any(
        q["window_id"] == "W-SHIFT" and q["reason"] == "quota_exhausted" and q["tests"] == 4
        for q in res_small["queued"]
    )

    res_none = resolve_exploration_priority(windows, 0)
    assert res_none["exploration_tests"] == 0
    assert res_none["scheduled"] == []
    assert res_none["exploration_ratio"] == 0.0
    assert all(
        q["reason"] in ("production_peak_queued", "quota_exhausted")
        for q in res_none["queued"]
    )


def test_serialize_write_dedupes_by_idempotency_key(system):
    calls: list[int] = []

    def perform():
        calls.append(len(calls) + 1)
        return WriteOutcome(
            ok=True, applied={"power_kw": 3.02}, readback={"power_kw": 3.02},
            readback_ok=True, readback_status_code="OK", latency_ms=12.0,
        )

    bus = system.world.app_bus
    o1 = serialize_write(bus, "S-SER", "SER:1", perform)
    o2 = serialize_write(bus, "S-SER", "SER:1", perform)
    o3 = serialize_write(bus, "S-SER", "SER:2", perform)
    assert o1.ok and o2.ok and o3.ok
    assert len(calls) == 2
    assert "idempotent_replay" not in o1.detail
    assert o2.detail.get("idempotent_replay") is True
    assert bus.overlaps_detected() is False
    assert bus.snapshot_stats()["max_concurrent_writers"] == 1
