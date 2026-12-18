"""七道门控 G1–G7 与 G6 双签授权：单元级覆盖 通过/拒绝/截断/排队/超时跳过/冻结。"""
from __future__ import annotations

import copy

import pytest

from wonsor_mas.core.clock import Clock
from wonsor_mas.core.errors import ApprovalError
from wonsor_mas.governance.auth import (
    REQUIRED_SIGNERS, ApprovalService, AuthToken, validate_token,
)
from wonsor_mas.governance.gates import (
    FORMING_LIMITS, G2_SINGLE_LIMITS, G3_INTERVAL_SEAMS, GateContext, WatchdogState,
    check_bias_freeze, evaluate_gates,
)
from wonsor_mas.runtime import default_cards

CARD = default_cards()[0]
BASELINE = dict(CARD["baseline_params"])
WINDOWS = {k: tuple(v) for k, v in CARD["param_windows"].items()}


class _Coverage:
    def __init__(self, ok: bool = True):
        self.ok = ok

    def covers(self, params: dict) -> bool:
        return self.ok

    def to_dict(self) -> dict:
        return {"stub": True, "covered": self.ok}


class SimTimeoutError(Exception):
    pass


def _sim_ok(params: dict) -> dict:
    return {
        "ok": True, "predicted_penetration_mm": 1.22,
        "forming": {"porosity_risk": 0.1, "undercut_risk": 0.1, "spatter_risk": 0.1},
        "model_version": "SIM-TEST-1",
    }


def _token(level: str = "L2", changes: dict | None = None, signers: list | None = None,
           ttl_ms: float = 600_000.0, clock: Clock | None = None) -> AuthToken:
    svc = ApprovalService(clock or Clock())
    ch = {"power_kw": 0.1, "speed_m_per_min": 0.1} if changes is None else changes
    sg = sorted(REQUIRED_SIGNERS[level]) if signers is None else signers
    return svc.grant_token(level, ch, sg, ttl_ms=ttl_ms)


def _ctx(**over) -> GateContext:
    baseline = dict(BASELINE)
    current = dict(BASELINE)
    candidate = {**BASELINE, "power_kw": 3.02}
    kw = dict(
        seam_id="S-GATE", trace_key="S-GATE|T-GATE", level="L2",
        material="aluminum", thickness_mm=1.5, joint_type="butt", equipment_state="normal",
        baseline=baseline, current=current, candidate=candidate,
        process_card=CARD, param_windows=dict(WINDOWS), coverage=_Coverage(True),
        seam_index=100, change_history=[], cumulative_offsets={},
        sim_runner=_sim_ok, auth_token=_token("L2"), watchdog=WatchdogState(),
        now_ms=1000.0, model_version="M-TEST", card_version="V1.0",
    )
    kw.update(over)
    return GateContext(**kw)


# ------------------------------------------------------------------ 全通过
def test_all_gates_pass_apply():
    ctx = _ctx()
    d = evaluate_gates(ctx)
    assert d.allowed is True
    assert d.decision == "APPLY"
    assert d.reason == "all_gates_passed"
    assert [o.gate for o in d.outcomes] == ["G1", "G2", "G3", "G4", "G5", "G6", "G7"]
    assert all(o.passed for o in d.outcomes)
    assert d.outcome("G1").reason == "within_boundary_and_coverage"
    assert d.outcome("G2").reason == "within_single_step_limit"
    assert d.outcome("G3").reason == "rate_limit_ok"
    assert d.outcome("G4").reason == "simulation_preview_ok"
    assert d.outcome("G5").reason == "process_rules_ok"
    assert d.outcome("G6").reason == "dual_sign_ok"
    assert d.outcome("G7").reason == "watchdog_ok"
    assert d.effective_candidate["power_kw"] == pytest.approx(3.02)
    assert d.freeze_requested is False
    assert len(d.to_dict()["outcomes"]) == 7


def test_g2_constants_match_table():
    assert G2_SINGLE_LIMITS == {"power_kw": 0.05, "speed_m_per_min": 0.03, "defocus_mm": 0.3}
    assert FORMING_LIMITS == {"porosity_risk": 0.6, "undercut_risk": 0.5, "spatter_risk": 0.7}
    assert G3_INTERVAL_SEAMS == 20


# ------------------------------------------------------------------ G1
def test_g1_out_of_hard_boundary_rejects():
    cand = {**BASELINE, "power_kw": 3.5}          # 超出工艺卡窗口 [2.7, 3.3]
    d = evaluate_gates(_ctx(candidate=cand))
    assert d.allowed is False and d.decision == "REJECT"
    assert d.reason == "out_of_hard_boundary"
    assert [o.gate for o in d.outcomes] == ["G1"]
    g1 = d.outcome("G1")
    assert g1.passed is False and g1.evidence["boundary_definition_version"] == "V1.0"
    v = g1.evidence["violations"][0]
    assert v["param"] == "power_kw" and v["reason"] == "out_of_hard_boundary"
    assert v["allowed"] == [2.7, 3.3]


def test_g1_out_of_sample_coverage_rejects():
    d = evaluate_gates(_ctx(coverage=_Coverage(False)))
    assert d.allowed is False
    assert d.reason == "out_of_sample_coverage"
    g1 = d.outcome("G1")
    assert g1.evidence["coverage"]["available"] is True
    assert g1.evidence["coverage"]["covered"] is False
    assert g1.evidence["violations"][0]["reason"] == "out_of_sample_coverage"

    # 未提供覆盖信息同样不得放行（不得默认覆盖）
    d2 = evaluate_gates(_ctx(coverage=None))
    assert d2.allowed is False
    assert d2.reason == "out_of_sample_coverage"
    assert d2.outcome("G1").evidence["coverage"]["available"] is False


# ------------------------------------------------------------------ G2
def test_g2_truncates_oversized_single_step():
    cand = {**BASELINE, "power_kw": 3.28}         # delta 0.28 > 5%*3.0=0.15
    d = evaluate_gates(_ctx(candidate=cand, auth_token=_token("L2", {"power_kw": 0.2})))
    assert d.allowed is True and d.decision == "APPLY"
    g2 = d.outcome("G2")
    assert g2.decision == "TRUNCATE" and g2.passed is True
    assert g2.reason == "single_step_truncated"
    assert g2.evidence["truncated"] is True
    tr = g2.evidence["truncations"]["power_kw"]
    assert tr["from"] == pytest.approx(3.28)
    assert tr["to"] == pytest.approx(3.15)
    assert tr["max_delta"] == pytest.approx(0.15)
    assert d.effective_candidate["power_kw"] == pytest.approx(3.15)
    # 截断后的有效变更进入 G6 校验（0.15 <= 0.2）
    assert d.outcome("G6").evidence["changes"]["power_kw"] == pytest.approx(0.15)


def test_g2_defocus_truncates_to_absolute_limit():
    cand = {**BASELINE, "defocus_mm": 0.5}        # 离焦限幅为绝对 0.3mm
    d = evaluate_gates(_ctx(candidate=cand, auth_token=_token("L2", {"defocus_mm": 0.3})))
    assert d.allowed is True and d.decision == "APPLY"
    g2 = d.outcome("G2")
    assert g2.decision == "TRUNCATE"
    assert g2.evidence["truncations"]["defocus_mm"]["to"] == pytest.approx(0.3)
    assert d.effective_candidate["defocus_mm"] == pytest.approx(0.3)


def test_g2_no_effective_change_returns_no_change():
    d = evaluate_gates(_ctx(candidate=dict(BASELINE)))
    assert d.allowed is False
    assert d.decision == "NO_CHANGE"
    assert d.reason == "no_effective_change_after_truncation"
    assert [o.gate for o in d.outcomes] == ["G1", "G2"]


# ------------------------------------------------------------------ G3
def test_g3_cooldown_queues_within_20_seams():
    ctx = _ctx(seam_index=100, change_history=[{"dim": "power_kw", "seam_index": 95}])
    d = evaluate_gates(ctx)
    assert d.allowed is False and d.decision == "QUEUE"
    assert d.reason == "rate_limit_cooldown:power_kw:5/20"
    g3 = d.outcome("G3")
    assert g3.passed is False and g3.decision == "QUEUE"
    assert g3.evidence["cooldowns"]["power_kw"] == {"last_change_seam_index": 95, "gap": 5}
    assert g3.evidence["queue_until"]["seam_index"] == 120


def test_g3_cooldown_expires_at_exact_interval_and_ignores_other_dims():
    d = evaluate_gates(_ctx(seam_index=100, change_history=[{"dim": "power_kw", "seam_index": 80}]))
    assert d.allowed is True and d.decision == "APPLY"
    assert d.outcome("G3").reason == "rate_limit_ok"

    d2 = evaluate_gates(_ctx(seam_index=100, change_history=[{"dim": "speed_m_per_min", "seam_index": 100}]))
    assert d2.allowed is True and d2.decision == "APPLY"


def test_g3_cumulative_offset_8pct_rejects_and_requests_freeze():
    current = {**BASELINE, "power_kw": 3.2}       # 已相对基线 +6.67%
    cand = {**BASELINE, "power_kw": 3.3}          # 再 +0.10（限幅内），累计 +10%
    d = evaluate_gates(_ctx(current=current, candidate=cand))
    assert d.allowed is False and d.decision == "REJECT"
    assert d.reason.startswith("cumulative_offset_limit_8pct:power_kw:")
    assert d.reason.endswith("manual_reset_required")
    assert d.freeze_requested is True
    assert d.evidence.get("redline") == "R-3"
    g3 = d.outcome("G3")
    assert g3.passed is False
    assert g3.evidence["manual_reset_required"] is True
    assert g3.evidence["redline"] == "R-3"
    assert g3.evidence["cumulative_offsets"]["power_kw"]["prospective_pct"] == pytest.approx(10.0)
    assert [o.gate for o in d.outcomes] == ["G1", "G2", "G3"]


# ------------------------------------------------------------------ G4
def test_g4_requires_simulation_preview():
    d = evaluate_gates(_ctx(sim_runner=None))
    assert d.allowed is False and d.decision == "REJECT"
    assert d.reason == "simulation_not_provided"
    assert [o.gate for o in d.outcomes] == ["G1", "G2", "G3", "G4"]


def test_g4_timeout_skips_and_records_degradation():
    def _timeout(params):
        raise SimTimeoutError("sim service timeout")

    d = evaluate_gates(_ctx(sim_runner=_timeout))
    assert d.allowed is True and d.decision == "APPLY"
    g4 = d.outcome("G4")
    assert g4.passed is True and g4.decision == "SKIP_TIMEOUT"
    assert g4.reason == "simulation_timeout_skipped"
    assert g4.evidence["timeout_degraded"] is True
    assert "sim service timeout" in g4.evidence["error"]

    d2 = evaluate_gates(_ctx(sim_runner=lambda p: {"timeout": True}))
    assert d2.allowed is True
    assert d2.outcome("G4").decision == "SKIP_TIMEOUT"
    assert d2.outcome("G4").evidence["timeout_degraded"] is True


def test_g4_simulation_failure_and_out_of_bounds_reject():
    def _boom(params):
        raise ValueError("sim crashed")

    d_fail = evaluate_gates(_ctx(sim_runner=_boom))
    assert d_fail.allowed is False and d_fail.reason == "simulation_failed"
    assert "ValueError" in d_fail.outcome("G4").evidence["error"]

    d_notok = evaluate_gates(_ctx(sim_runner=lambda p: {"ok": False, "error": "no converged"}))
    assert d_notok.allowed is False and d_notok.reason == "simulation_failed"

    d_pred = evaluate_gates(_ctx(sim_runner=lambda p: {
        "ok": True, "predicted_penetration_mm": 0.7, "forming": {},
    }))
    assert d_pred.allowed is False and d_pred.reason == "simulation_out_of_bounds"
    g4 = d_pred.outcome("G4")
    assert g4.evidence["counterexample"] is True
    assert g4.evidence["violations"][0]["metric"] == "predicted_penetration_mm"

    d_forming = evaluate_gates(_ctx(sim_runner=lambda p: {
        "ok": True, "predicted_penetration_mm": 1.25, "forming": {"porosity_risk": 0.9},
    }))
    assert d_forming.allowed is False and d_forming.reason == "simulation_out_of_bounds"
    v = d_forming.outcome("G4").evidence["violations"][0]
    assert v["metric"] == "porosity_risk" and v["limit"] == 0.6 and v["value"] == 0.9


# ------------------------------------------------------------------ G5
def test_g5_process_card_rule_conflict_rejects():
    # 工艺卡 5.2：保护气流量不低于 12 L/min；当前/候选均在硬边界内，仅违反工艺规则
    base = {**BASELINE, "gas_flow_lpm": 11.5}
    cur = dict(base)
    cand = {**base, "gas_flow_lpm": 11.8}
    d = evaluate_gates(_ctx(
        baseline=base, current=cur, candidate=cand,
        auth_token=_token("L2", {"gas_flow_lpm": 0.5}),
    ))
    assert d.allowed is False and d.decision == "REJECT"
    assert d.reason == "process_rule_conflict"
    g5 = d.outcome("G5")
    assert g5.passed is False
    assert g5.evidence["triggered_clauses"] == ["工艺卡 5.2"]
    conflict = g5.evidence["conflicts"][0]
    assert conflict["rule_id"] == "R-AL-01"
    assert conflict["param"] == "gas_flow_lpm"
    assert conflict["op"] == ">=" and conflict["value"] == 12.0
    assert conflict["candidate_value"] == pytest.approx(11.8)
    assert set(g5.evidence["checked_rules"]) == {"R-AL-01", "R-AL-02"}


def test_g5_synthetic_rule_conflict_reported():
    card = copy.deepcopy(CARD)
    card["rules"].append({
        "rule_id": "R-SYN-01", "clause": "合成条款 9.9", "param": "power_kw",
        "op": "<=", "value": 3.01, "description": "合成上限",
    })
    d = evaluate_gates(_ctx(process_card=card))
    assert d.allowed is False and d.reason == "process_rule_conflict"
    conflicts = d.outcome("G5").evidence["conflicts"]
    assert [c["rule_id"] for c in conflicts] == ["R-SYN-01"]
    assert d.outcome("G5").evidence["triggered_clauses"] == ["合成条款 9.9"]


# ------------------------------------------------------------------ G6
def test_g6_missing_token_queues_to_manual_confirm():
    d = evaluate_gates(_ctx(auth_token=None))
    assert d.allowed is False and d.decision == "QUEUE"
    assert d.reason == "auth_required:manual_confirm_queue"
    g6 = d.outcome("G6")
    assert g6.passed is False and g6.decision == "QUEUE"
    assert g6.evidence["auth_token"] is None
    assert g6.evidence["changes"]["power_kw"] == pytest.approx(0.02)
    assert [o.gate for o in d.outcomes] == ["G1", "G2", "G3", "G4", "G5", "G6"]


def test_g6_invalid_tokens_queue_with_reason():
    clock = Clock()
    expired = _token("L2", ttl_ms=100.0, clock=clock)
    clock.advance(200.0)
    d_exp = evaluate_gates(_ctx(auth_token=expired, now_ms=clock.now_ms()))
    assert d_exp.decision == "QUEUE" and d_exp.reason == "auth_invalid:expired"

    l3 = _token("L3")
    d_lvl = evaluate_gates(_ctx(auth_token=l3, level="L2"))
    assert d_lvl.decision == "QUEUE" and d_lvl.reason == "auth_invalid:level_mismatch:L3!=L2"

    bad_signers = AuthToken(
        token_id="AUTH-BAD", level="L2", scope_dims=frozenset({"power_kw"}),
        max_delta={"power_kw": 0.1}, signers=frozenset({"process_engineer"}),
        issued_at_ms=0.0, expires_at_ms=10**9,
    )
    d_sig = evaluate_gates(_ctx(auth_token=bad_signers))
    assert d_sig.decision == "QUEUE"
    assert d_sig.reason == "auth_invalid:missing_signers:['shift_confirm']"

    scope_speed = _token("L2", {"speed_m_per_min": 0.1})
    d_scope = evaluate_gates(_ctx(auth_token=scope_speed))
    assert d_scope.decision == "QUEUE" and d_scope.reason == "auth_invalid:out_of_scope:power_kw"

    small = _token("L2", {"power_kw": 0.01})
    d_mag = evaluate_gates(_ctx(auth_token=small))
    assert d_mag.decision == "QUEUE"
    assert d_mag.reason == "auth_invalid:exceeds_scope:power_kw:0.02>0.01"


# ------------------------------------------------------------------ G7
def test_g7_watchdog_frozen_states_reject():
    d1 = evaluate_gates(_ctx(watchdog=WatchdogState(frozen=True, reason="R-2_bias_exceeded")))
    assert d1.allowed is False and d1.decision == "REJECT"
    assert d1.reason == "watchdog_frozen:R-2_bias_exceeded"
    assert [o.gate for o in d1.outcomes] == ["G1", "G2", "G3", "G4", "G5", "G6", "G7"]
    assert d1.outcome("G7").passed is False

    d2 = evaluate_gates(_ctx(watchdog=WatchdogState(missed_seams=4)))
    assert d2.reason == "watchdog_frozen:detection_lost_over_3_seams"

    d3 = evaluate_gates(_ctx(watchdog=WatchdogState(confidence_declining=True)))
    assert d3.reason == "watchdog_frozen:confidence_declining"

    d4 = evaluate_gates(_ctx(watchdog=None))
    assert d4.allowed is True
    assert d4.outcome("G7").reason == "watchdog_not_observed"


def test_check_bias_freeze_boundary():
    assert check_bias_freeze(None) is None
    assert check_bias_freeze(0.0) is None
    assert check_bias_freeze(0.1) is None                 # |b| = 0.1mm 恰在红线内
    msg = check_bias_freeze(0.2)
    assert msg is not None and "红线二" in msg and "0.200mm" in msg and "0.1mm" in msg
    assert "冻结闭环" in msg
    assert check_bias_freeze(-0.2) is not None


# ------------------------------------------------------------------ 授权服务
def test_approval_service_grant_and_validate():
    svc = ApprovalService(Clock())
    with pytest.raises(ApprovalError):
        svc.grant_token("L1", {"power_kw": 0.1}, ["process_engineer", "shift_confirm"])
    with pytest.raises(ApprovalError) as ei:
        svc.grant_token("L2", {"power_kw": 0.1}, ["process_engineer"])
    assert "shift_confirm" in str(ei.value)
    with pytest.raises(ApprovalError):
        svc.grant_token("L3", {"power_kw": 0.1}, ["process_engineer", "shift_confirm"])

    tok = svc.grant_token("L2", {"power_kw": 0.1, "speed_m_per_min": 0.05},
                          ["process_engineer", "shift_confirm"])
    assert svc.get(tok.token_id) is tok
    assert tok.scope_dims == frozenset({"power_kw", "speed_m_per_min"})
    assert tok.max_delta == {"power_kw": 0.1, "speed_m_per_min": 0.05}
    assert tok.expires_at_ms == 600_000.0
    assert tok.to_dict()["signers"] == ["process_engineer", "shift_confirm"]

    assert validate_token(tok, level="L2", changes={"power_kw": 0.1}, now_ms=1000.0) == (True, "ok")
    assert validate_token(tok, level="L2", changes={}, now_ms=1000.0) == (True, "ok")
    ok, why = validate_token(tok, level="L2", changes={"speed_m_per_min": 0.06}, now_ms=1000.0)
    assert (ok, why) == (False, "exceeds_scope:speed_m_per_min:0.06>0.05")
    assert validate_token(tok, level="L2", changes={"power_kw": 0.05}, now_ms=600_001.0) == (False, "expired")

    l3 = svc.grant_token("L3", {"power_kw": 0.1}, ["process", "production"])
    assert validate_token(l3, level="L3", changes={"power_kw": 0.1}, now_ms=1000.0) == (True, "ok")
    assert validate_token(l3, level="L2", changes={"power_kw": 0.1}, now_ms=1000.0)[1].startswith("level_mismatch:")

    svc.revoke(tok.token_id)
    assert svc.get(tok.token_id) is None
    assert svc.all_tokens() == [l3]


# ------------------------------------------------------------------ SA-07 集成
def test_sa07_frozen_guardian_short_circuits_all_gates(system):
    g = system.guardian
    g.freeze("R-2_bias_exceeded", {"bias_mm": 0.2})
    d = g.evaluate_and_authorize(_ctx(trace_key="S-FZ|T-FZ"))
    assert d.allowed is False
    assert d.decision == "REJECT"
    assert d.reason == "watchdog_frozen:R-2_bias_exceeded"
    assert len(d.outcomes) == 1 and d.outcomes[0].gate == "G7"
    assert d.evidence["frozen"] is True and d.evidence["rejected_by"] == "SA-07"
    assert g.veto_log and g.veto_log[-1]["seam_id"] == "S-GATE"
    recs = [r for r in system.audit.records() if r.action == "gates.decision"]
    assert recs and recs[-1].detail["allowed"] is False
    assert recs[-1].detail["gates"] == ["G7"]


def test_sa07_allows_and_logs_decision(system):
    g = system.guardian
    d = g.evaluate_and_authorize(_ctx(trace_key="S-OK|T-OK"))
    assert d.allowed is True and d.decision == "APPLY"
    assert g.decision_log[-1]["decision"]["allowed"] is True
    assert g.veto_log == []
    recs = [r for r in system.audit.records() if r.action == "gates.decision"]
    assert recs and recs[-1].detail["allowed"] is True
    assert recs[-1].detail["gates"] == ["G1", "G2", "G3", "G4", "G5", "G6", "G7"]
    assert recs[-1].trace_key == "S-OK|T-OK"
