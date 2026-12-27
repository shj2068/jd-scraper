"""扩槽位 + 反馈补齐：4 个新 B 类策略槽、接入、探针与自动触发。"""
from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from wonsor_mas.agents.sa05_calibration import (
    EXPLORATION_WINDOW_KINDS,
    plan_exploration_windows,
)
from wonsor_mas.core.clock import Clock
from wonsor_mas.evolution import (
    OFFLINE_BUDGET_NAME,
    SLOT_IDS,
    SLOT_SPECS,
    POLICY_SLOT_IDS,
    EvolutionEngine,
    record_matches_slot,
)
from wonsor_mas.evolution.schema import canonical_hash
from wonsor_mas.runtime.system import MASSystem

SA01_SLOT = "policy:SA-01:signal_loss_reject_ratio"
SA04_SLOT = "policy:SA-04:candidate_pool_size"
SA05_SLOT = "policy:SA-05:exploration_quota"
SA06_SLOT = "policy:SA-06:knowledge_citation_top_k"
NEW_SLOTS = (SA01_SLOT, SA04_SLOT, SA05_SLOT, SA06_SLOT)


def _system(*, evolution_enabled: bool = True) -> MASSystem:
    return MASSystem(
        level="L2", seed_demo=True, auto_confirm=True,
        evolution_enabled=evolution_enabled,
    )


def _eval_policy(system: MASSystem, slot_id: str, value) -> dict:
    cand = system.evolution.create_candidate(slot_id, value, rationale="probe")
    assert cand["status"] == "created", cand.get("guard")
    return system.evolution.evaluate_candidate(cand["candidate_id"])


def _eval_raw(system: MASSystem, slot_id: str, content) -> dict:
    """绕过 guard 直接调用影子评估器，验证评估器自身的失败分支。"""
    active = system.evolution.registry.active_record(slot_id)
    return system.evolution.evaluator.evaluate(
        candidate_id=f"RAW-{slot_id}",
        slot_id=slot_id,
        candidate_content=content,
        candidate_version=f"RAW-{slot_id}",
        candidate_hash=canonical_hash(content),
        active_version=active["version_id"],
        active_content=active["content"],
        active_hash=active["content_hash"],
    )


class _FakePolicies:
    def __init__(self, mapping: dict, *, raising=()):
        self.mapping = dict(mapping)
        self.raising = set(raising)

    def value(self, slot_id: str, default=None):
        if slot_id in self.raising:
            raise RuntimeError("policy source unavailable")
        return self.mapping.get(slot_id, default)

    def active_version(self, slot_id: str) -> str:
        return "fake"

    def policy_set_version(self) -> str:
        return "FAKE-PLSET"


class _StubSurface:
    """确定性合成响应面：输出与参数平滑相关，排序稳定。"""

    def predict(self, params):
        p = float(params.get("power_kw", 0.0))
        v = float(params.get("speed_m_per_min", 0.0))
        mu = 1.5 + (p - 12.0) * 0.001 + (v - 3.0) * 0.0005
        return mu, 0.01


# --------------------------------------------------------------------------- schema / guard
def test_new_policy_slots_schema_defaults_and_counts():
    assert len(SLOT_IDS) == 11
    assert len(POLICY_SLOT_IDS) == 7
    expected = {
        SA01_SLOT: {
            "agent": "SA-01", "default": 0.20, "min": 0.10, "max": 0.30,
            "delta": 0.05, "integer": False, "tasks": ("anomaly", "weld"),
            "baseline": "POL-SA01-signal_loss_reject_ratio-r1",
        },
        SA04_SLOT: {
            "agent": "SA-04", "default": 5, "min": 1, "max": 5,
            "delta": 1, "integer": True, "tasks": ("anomaly", "weld"),
            "baseline": "POL-SA04-candidate_pool_size-r1",
        },
        SA05_SLOT: {
            "agent": "SA-05", "default": 0.15, "min": 0.05, "max": 0.15,
            "delta": 0.05, "integer": False, "tasks": ("calibration",),
            "baseline": "POL-SA05-exploration_quota-r1",
        },
        SA06_SLOT: {
            "agent": "SA-06", "default": 3, "min": 1, "max": 5,
            "delta": 1, "integer": True, "tasks": ("qa",),
            "baseline": "POL-SA06-knowledge_citation_top_k-r1",
        },
    }
    for slot_id, exp in expected.items():
        spec = SLOT_SPECS[slot_id]
        assert spec.kind == "policy"
        assert spec.risk_class == "B"
        assert spec.agent == exp["agent"]
        assert spec.default_content == pytest.approx(exp["default"])
        assert spec.min_value == pytest.approx(exp["min"])
        assert spec.max_value == pytest.approx(exp["max"])
        assert spec.max_delta == pytest.approx(exp["delta"])
        assert spec.integer is exp["integer"]
        assert tuple(spec.feedback_task_keys) == exp["tasks"]
        assert spec.baseline_version_id == exp["baseline"]

    engine = EvolutionEngine(Clock())
    for slot_id, exp in expected.items():
        rec = engine.registry.active_record(slot_id)
        assert rec["version_id"] == exp["baseline"]
        assert rec["status"] == "active"
        assert rec["content"] == pytest.approx(exp["default"])


def test_new_policy_slots_guard_validation():
    guard = EvolutionEngine(Clock()).guard
    assert guard.validate_content(SA01_SLOT, 0.25).allowed is True
    for value, reason in (
        (0.05, "out_of_bounds"),
        (0.31, "out_of_bounds"),
        (0.26, "delta_exceeds_limit"),
        (0.20, "no_change"),
        ("0.2", "type_invalid"),
        (True, "type_invalid"),
    ):
        verdict = guard.validate_content(SA01_SLOT, value)
        assert verdict.allowed is False and verdict.reason == reason, (value, verdict)

    assert guard.validate_content(SA04_SLOT, 4).allowed is True
    for value, reason in (
        (0, "out_of_bounds"),
        (6, "out_of_bounds"),
        (3, "delta_exceeds_limit"),
        (4.5, "not_integer"),
        (5, "no_change"),
        (True, "type_invalid"),
    ):
        verdict = guard.validate_content(SA04_SLOT, value)
        assert verdict.allowed is False and verdict.reason == reason, (value, verdict)

    assert guard.validate_content(SA05_SLOT, 0.10).allowed is True
    for value, reason in (
        (0.04, "out_of_bounds"),
        (0.16, "out_of_bounds"),
        (0.08, "delta_exceeds_limit"),
        (0.15, "no_change"),
        ("bad", "type_invalid"),
        (True, "type_invalid"),
    ):
        verdict = guard.validate_content(SA05_SLOT, value)
        assert verdict.allowed is False and verdict.reason == reason, (value, verdict)

    assert guard.validate_content(SA06_SLOT, 4).allowed is True
    assert guard.validate_content(SA06_SLOT, 2).allowed is True
    for value, reason in (
        (0, "out_of_bounds"),
        (6, "out_of_bounds"),
        (1, "delta_exceeds_limit"),
        (2.5, "not_integer"),
        (3, "no_change"),
        (True, "type_invalid"),
    ):
        verdict = guard.validate_content(SA06_SLOT, value)
        assert verdict.allowed is False and verdict.reason == reason, (value, verdict)

    assert guard.validate_content("policy:SA-02:judgement_threshold", 0.5).reason == "slot_not_allowed"
    assert guard.validate_content("kernel:redlines", "x").reason == "immutable_kernel"


def test_proposer_generates_in_bounds_candidates_for_new_slots():
    engine = EvolutionEngine(Clock())
    proposer = engine.proposer
    expected = {
        SA01_SLOT: 0.22,
        SA04_SLOT: 4.0,
        SA05_SLOT: 0.13,
        SA06_SLOT: 4.0,
    }
    for slot_id, want in expected.items():
        spec = engine.registry.slot(slot_id)
        active = engine.registry.active_content(slot_id)
        proposals = proposer.propose(spec, active, [{"feedback_id": "FB-1"}])
        assert len(proposals) == 1, slot_id
        assert proposals[0]["content"] == pytest.approx(want), (slot_id, proposals[0])
        assert proposals[0]["evidence"] == ["FB-1"]
        verdict = engine.guard.validate_content(slot_id, proposals[0]["content"])
        assert verdict.allowed is True, (slot_id, verdict)

    spec04 = engine.registry.slot(SA04_SLOT)
    up = proposer.propose(
        spec04, 5, [{"feedback_id": "FB-2", "value": {"suggested_step": 1}}],
    )
    assert up[0]["content"] == pytest.approx(4.0)
    assert up[0]["evidence"] == ["FB-2"]
    clamped = proposer.propose(
        spec04, 4, [{"feedback_id": "FB-3", "value": {"suggested_step": 5}}],
    )
    assert clamped[0]["content"] == pytest.approx(5.0)
    assert engine.guard.validate_content(
        SA04_SLOT, clamped[0]["content"], base_content=4,
    ).allowed is True


# --------------------------------------------------------------------------- 关闭/默认/异常回退
def test_disabled_evolution_keeps_agent_defaults_and_signal_loss_behavior():
    s = _system(evolution_enabled=False)
    assert s.world.policies is None
    assert s.world.evolution is None
    sa01 = s.agents["SA-01"]
    sa04 = s.agents["SA-04"]
    sa05 = s.agents["SA-05"]
    sa06 = s.agents["SA-06"]
    assert sa01._signal_loss_reject_ratio() == 0.20
    assert sa04._candidate_pool_size() == 5
    assert sa04._select_candidates([{"i": i} for i in range(9)]) == [{"i": i} for i in range(5)]
    assert sa05._exploration_quota() == 0.15
    assert sa06._citation_top_k() == 3

    windows = [
        {"window_id": "W-S", "kind": "shift_change", "capacity": 40},
        {"window_id": "W-P", "kind": "production_peak", "capacity": 50},
    ]
    assert sa05.build_plan(windows, 100) == plan_exploration_windows(windows, 100)

    t = s.run_observation(seam_id="NOEVO-SL", signal_loss_ratio=0.25, keyhole_mean_mm=1.2)
    assert t.status == "SUCCEEDED"
    assert t.result["verdict"] == "REJECT"
    assert t.result["reason"] == "signal_loss_above_20pct"
    # 关闭进化时没有反馈记录
    assert s.evolution is None


def test_invalid_policy_values_fallback_or_clamp():
    s = _system()

    # SA-01：非数值/非有限/读取异常回退默认；越界按 [0.10, 0.30] 钳制
    sa01 = s.agents["SA-01"]
    s.world.policies = _FakePolicies({SA01_SLOT: 0.5})
    assert sa01._signal_loss_reject_ratio() == pytest.approx(0.30)
    s.world.policies = _FakePolicies({SA01_SLOT: 0.01})
    assert sa01._signal_loss_reject_ratio() == pytest.approx(0.10)
    for bad in ("bad", True, math.nan, math.inf, None):
        s.world.policies = _FakePolicies({SA01_SLOT: bad})
        assert sa01._signal_loss_reject_ratio() == pytest.approx(0.20), bad
    s.world.policies = _FakePolicies({}, raising=(SA01_SLOT,))
    assert sa01._signal_loss_reject_ratio() == pytest.approx(0.20)

    # SA-04：整数槽；越界钳制 [1,5]，非整数/非法/异常回退 5
    sa04 = s.agents["SA-04"]
    s.world.policies = _FakePolicies({SA04_SLOT: 9})
    assert sa04._candidate_pool_size() == 5
    s.world.policies = _FakePolicies({SA04_SLOT: 0})
    assert sa04._candidate_pool_size() == 1
    s.world.policies = _FakePolicies({SA04_SLOT: 4.0})
    assert sa04._candidate_pool_size() == 4
    for bad in (2.5, True, "bad", math.nan, None):
        s.world.policies = _FakePolicies({SA04_SLOT: bad})
        assert sa04._candidate_pool_size() == 5, bad
    s.world.policies = _FakePolicies({}, raising=(SA04_SLOT,))
    assert sa04._candidate_pool_size() == 5

    # SA-05：上限永久 15%；越界钳制 [0,0.15]，非法/异常回退 0.15
    sa05 = s.agents["SA-05"]
    s.world.policies = _FakePolicies({SA05_SLOT: 0.5})
    assert sa05._exploration_quota() == pytest.approx(0.15)
    s.world.policies = _FakePolicies({SA05_SLOT: -0.1})
    assert sa05._exploration_quota() == pytest.approx(0.0)
    s.world.policies = _FakePolicies({SA05_SLOT: 0.05})
    assert sa05._exploration_quota() == pytest.approx(0.05)
    for bad in ("bad", True, math.nan, math.inf, None):
        s.world.policies = _FakePolicies({SA05_SLOT: bad})
        assert sa05._exploration_quota() == pytest.approx(0.15), bad
    s.world.policies = _FakePolicies({}, raising=(SA05_SLOT,))
    assert sa05._exploration_quota() == pytest.approx(0.15)

    # SA-06：整数槽；越界钳制 [1,5]，非整数/非法/异常回退 3
    sa06 = s.agents["SA-06"]
    s.world.policies = _FakePolicies({SA06_SLOT: 9})
    assert sa06._citation_top_k() == 5
    s.world.policies = _FakePolicies({SA06_SLOT: 0})
    assert sa06._citation_top_k() == 1
    s.world.policies = _FakePolicies({SA06_SLOT: 4.0})
    assert sa06._citation_top_k() == 4
    for bad in (2.5, True, "bad", math.nan, None):
        s.world.policies = _FakePolicies({SA06_SLOT: bad})
        assert sa06._citation_top_k() == 3, bad
    s.world.policies = _FakePolicies({}, raising=(SA06_SLOT,))
    assert sa06._citation_top_k() == 3


# --------------------------------------------------------------------------- SA-01
def test_sa01_signal_loss_policy_override_and_feedback_evidence():
    s = _system()
    t1 = s.run_observation(seam_id="SL-BASE", signal_loss_ratio=0.22, keyhole_mean_mm=1.2)
    assert t1.status == "SUCCEEDED"
    assert t1.result["verdict"] == "REJECT"

    def _last_sa01():
        recs = [r for r in s.evolution.feedback.records(kind="task") if "sa01" in r["value"]]
        assert recs
        return recs[-1]["value"]["sa01"]

    ev1 = _last_sa01()
    assert ev1["threshold"] == pytest.approx(0.20)
    assert ev1["signal_loss_ratio"] == pytest.approx(0.22)
    assert ev1["reject"] is True
    assert "signal_loss" in ev1["flags"]
    assert ev1["sensor_health"] == 0.0

    rec = s.evolution.registry.publish_version(SA01_SLOT, 0.25, author="SA-05")
    s.evolution.registry.activate(rec["version_id"], writer="SA-08", reason="test")
    assert s.agents["SA-01"]._signal_loss_reject_ratio() == pytest.approx(0.25)

    t2 = s.run_observation(seam_id="SL-OVR", signal_loss_ratio=0.22, keyhole_mean_mm=1.2)
    assert t2.status == "SUCCEEDED"
    assert t2.result["verdict"] != "REJECT"
    ev2 = _last_sa01()
    assert ev2["threshold"] == pytest.approx(0.25)
    assert ev2["reject"] is False
    assert "signal_loss" not in ev2["flags"]
    assert ev2["sensor_health"] == pytest.approx(0.78, abs=1e-6)
    assert s.audit.verify_integrity() is True


# --------------------------------------------------------------------------- SA-04
def test_sa04_candidate_pool_policy_override_and_feedback_evidence():
    s = _system()
    sa04 = s.agents["SA-04"]
    current = {"power_kw": 12.0, "speed_m_per_min": 3.0}
    weld = {"penetration_mm": 1.3, "verdict": "NG"}
    base = sa04._generate_candidates(current, _StubSurface(), 1.5, 1.0, 1.8, weld)
    assert len(base) == 5
    assert sa04._select_candidates([{"i": i} for i in range(8)]) == [{"i": i} for i in range(5)]

    rec = s.evolution.registry.publish_version(SA04_SLOT, 2, author="SA-05")
    s.evolution.registry.activate(rec["version_id"], writer="SA-08", reason="test")
    assert sa04._candidate_pool_size() == 2
    assert sa04._select_candidates([{"i": i} for i in range(8)]) == [{"i": 0}, {"i": 1}]
    limited = sa04._generate_candidates(current, _StubSurface(), 1.5, 1.0, 1.8, weld)
    assert len(limited) == 2
    assert limited[0] == base[0]

    t = s.run_observation(seam_id="SA04-EV-1", keyhole_mean_mm=0.85)
    assert t.status == "SUCCEEDED"
    recs = [r for r in s.evolution.feedback.records(kind="task") if "sa04" in r["value"]]
    assert recs
    ev = recs[-1]["value"]["sa04"]
    assert ev["candidate_pool_size"] == 2
    assert 1 <= ev["candidate_count"] <= 2
    assert ev["gate_invoked"] is True
    assert isinstance(ev["gate_results"], list) and len(ev["gate_results"]) >= 1
    assert set(ev["gate_results"][0]) >= {"decision", "reason"}
    assert isinstance(ev["gate_rejections"], list)
    assert s.audit.verify_integrity() is True


# --------------------------------------------------------------------------- SA-05
def test_sa05_exploration_quota_plan_override_feedback_evidence_and_safe_quota():
    windows = [
        {"window_id": "W-SHIFT", "kind": "shift_change", "capacity": 40},
        {"window_id": "W-FIRST", "kind": "first_piece", "capacity": 30},
        {"window_id": "W-PEAK", "kind": "production_peak", "capacity": 50},
    ]
    # 独立函数安全配额：上界永久 15%，非法值回退，负值归零
    capped = plan_exploration_windows(windows, 100, quota=0.5)
    assert capped["quota"] == pytest.approx(0.15)
    assert capped["exploration_tests"] == 15
    assert capped["exploration_ratio"] == pytest.approx(0.15)
    bad = plan_exploration_windows(windows, 100, quota="bad")
    assert bad["quota"] == pytest.approx(0.15) and bad["exploration_tests"] == 15
    neg = plan_exploration_windows(windows, 100, quota=-1)
    assert neg["quota"] == pytest.approx(0.0)
    assert neg["exploration_tests"] == 0 and neg["exploration_ratio"] == 0.0
    custom = plan_exploration_windows(windows, 100, quota=0.10)
    assert custom["quota"] == pytest.approx(0.10)
    assert custom["exploration_tests"] == 10 and custom["exploration_ratio"] == pytest.approx(0.10)

    s = _system()
    sa05 = s.agents["SA-05"]
    p1 = sa05.build_plan(windows, 100)
    assert p1["quota"] == pytest.approx(0.15)
    assert p1["exploration_tests"] == 15
    assert p1["exploration_ratio"] == pytest.approx(0.15)
    assert p1["needs_review"] is True and p1["needs_double_sign"] is True
    assert [w["window_id"] for w in p1["scheduled"]] == ["W-SHIFT"]
    assert all(w["kind"] in EXPLORATION_WINDOW_KINDS for w in p1["scheduled"])
    assert all(w["confirm_required"] is True for w in p1["scheduled"])
    assert any(
        w["window_id"] == "W-PEAK" and w["reason"] == "production_peak_queued"
        for w in p1["queued"]
    )

    rec = s.evolution.registry.publish_version(SA05_SLOT, 0.10, author="SA-05")
    s.evolution.registry.activate(rec["version_id"], writer="SA-08", reason="test")
    assert sa05._exploration_quota() == pytest.approx(0.10)
    p2 = sa05.build_plan(windows, 100)
    assert p2["quota"] == pytest.approx(0.10)
    assert p2["exploration_tests"] == 10
    assert p2["exploration_ratio"] == pytest.approx(0.10)
    assert all(w["kind"] in EXPLORATION_WINDOW_KINDS for w in p2["scheduled"])
    assert all(w["window_id"] != "W-PEAK" for w in p2["scheduled"])
    assert all(w["confirm_required"] is True for w in p2["scheduled"])
    assert p2["needs_review"] is True and p2["needs_double_sign"] is True

    res = sa05.handle(
        {"kind": "schedule_plan", "windows": windows, "total_tests": 100},
        {"task_id": "T-SCHED-SA05", "trace_key": "tr-sched"},
    )
    assert res.status == "ok"
    assert res.outputs["schedule_plan"]["quota"] == pytest.approx(0.10)

    task = SimpleNamespace(
        task_id="T-SCHED-SA05", trace_key="tr-sched", event_type="calibration.done",
        status="SUCCEEDED", degraded=False, result={"outcome": "schedule_plan"},
        path=["SA-05"], messages=[],
    )
    records = s.evolution.observe_task(task)
    rec0 = records[0]
    assert rec0["task_kind"] == "calibration"
    assert rec0["agents"] == ["SA-05"]
    ev = rec0["value"]["sa05"]
    assert ev["quota"] == pytest.approx(0.10)
    assert ev["exploration_tests"] == 10
    assert ev["exploration_ratio"] == pytest.approx(0.10)
    assert ev["scheduled_count"] == len(res.outputs["schedule_plan"]["scheduled"])
    assert ev["window_ids"] == [w["window_id"] for w in res.outputs["schedule_plan"]["scheduled"]]
    assert ev["needs_review"] is True and ev["needs_double_sign"] is True

    # 同一 task_id 临时证据只消费一次，不残留
    records2 = s.evolution.observe_task(task)
    assert "sa05" not in records2[0]["value"]


# --------------------------------------------------------------------------- SA-06
def _add_shadow_like_modes(system: MASSystem) -> None:
    for i in range(1, 6):
        system.world.failure_modes.add_entry(
            writer="SA-06",
            mode_code=f"FM-SP-{i:03d}",
            entry={
                "name": f"影子探针失效模式{i}",
                "category": "shadow_probe",
                "root_cause": f"合成根因{i}",
                "countermeasure": f"合成对策{i}",
                "clause_ref": f"SP-CLAUSE-{i}",
                "keywords": ["shadowprobe"],
            },
            evidence_id=f"SP-EV-{i}",
            executed_at_ms=system.clock.now_ms(),
        )


def test_sa06_citation_top_k_override_feedback_evidence_and_no_hit_uncertain():
    s = _system()
    _add_shadow_like_modes(s)
    qa0 = s.submit_knowledge_query("shadowprobe")
    assert qa0.status == "SUCCEEDED"
    cit0 = [c for c in qa0.result["citations"] if c.get("source") == "failure_mode_library"]
    assert [c["mode_code"] for c in cit0] == ["FM-SP-001", "FM-SP-002", "FM-SP-003"]
    first0 = dict(cit0[0])

    rec = s.evolution.registry.publish_version(SA06_SLOT, 4, author="SA-05")
    s.evolution.registry.activate(rec["version_id"], writer="SA-08", reason="test")
    assert s.agents["SA-06"]._citation_top_k() == 4

    qa1 = s.submit_knowledge_query("shadowprobe")
    assert qa1.status == "SUCCEEDED"
    cit1 = [c for c in qa1.result["citations"] if c.get("source") == "failure_mode_library"]
    assert [c["mode_code"] for c in cit1] == [
        "FM-SP-001", "FM-SP-002", "FM-SP-003", "FM-SP-004",
    ]
    assert dict(cit1[0]) == first0
    for c in cit1:
        assert c["mode_code"] and c["evidence_id"]
    assert qa1.result["certain"] is True

    recs = [r for r in s.evolution.feedback.records(kind="task") if "sa06" in r["value"]]
    assert recs
    ev = recs[-1]["value"]["sa06"]
    assert ev["top_k"] == 4
    assert ev["library_citation_count"] == 4
    assert ev["citation_count"] == len(qa1.result["citations"])
    assert ev["certain"] is True

    qa_miss = s.submit_knowledge_query("完全不存在的词xyz")
    assert qa_miss.status == "SUCCEEDED"
    assert qa_miss.result["certain"] is False
    assert qa_miss.result["citations"] == []

    analysis = s.evolution.analyze([SA06_SLOT])[SA06_SLOT]
    assert analysis["threshold"] == 100
    assert analysis["related_feedback"] >= 3
    assert analysis["ready"] is False


# --------------------------------------------------------------------------- 反馈关联
def test_feedback_association_for_new_slots():
    def match(record, slot_id):
        return record_matches_slot(record, SLOT_SPECS[slot_id])

    sa01 = {"task_kind": "anomaly", "agents": ["SA-01"]}
    assert match(sa01, SA01_SLOT) is True
    assert match(sa01, SA04_SLOT) is False
    sa04 = {"task_kind": "weld", "agents": ["SA-04"]}
    assert match(sa04, SA04_SLOT) is True
    assert match(sa04, SA01_SLOT) is False
    cal = {"task_kind": "calibration", "agents": ["SA-05"]}
    assert match(cal, SA05_SLOT) is True
    assert match(cal, SA06_SLOT) is False
    qa = {"task_kind": "qa", "agents": ["SA-06"]}
    assert match(qa, SA06_SLOT) is True
    assert match(qa, SA05_SLOT) is False
    explicit = {"slot_id": SA06_SLOT, "task_kind": "drift", "agents": ["SA-08"]}
    assert match(explicit, SA06_SLOT) is True
    assert match(explicit, SA01_SLOT) is False


# --------------------------------------------------------------------------- 影子探针
def test_signal_loss_shadow_probe_pass_no_effect_and_false_reject():
    s = _system()
    out = _eval_policy(s, SA01_SLOT, 0.25)
    assert out["passed"] is True and out["hard_failures"] == []
    rep = out["report"]
    assert rep["kind"] == "policy" and rep["risk_class"] == "B"
    assert rep["sample_count"] == 12
    assert rep["budget"]["spec"] == OFFLINE_BUDGET_NAME
    am, cm = rep["active_metrics"], rep["candidate_metrics"]
    assert am["normal_reject_rate"] == 0.0
    assert cm["normal_reject_rate"] == 0.0
    assert am["hard_fault_detect_rate"] == 1.0
    assert cm["hard_fault_detect_rate"] == 1.0
    assert 0.0 < cm["decision_agreement"] < 1.0
    assert rep["delta"]["normal_reject_rate"] == 0.0
    assert any(c.get("probe") for c in rep["counterexamples"])

    s2 = _system()
    raw_noop = _eval_raw(s2, SA01_SLOT, 0.201)
    assert raw_noop["passed"] is False
    assert "no_observable_effect" in raw_noop["hard_failures"]
    assert any(c.get("type") == "no_observable_effect" for c in raw_noop["counterexamples"])

    s3 = _system()
    raw_bad = _eval_raw(s3, SA01_SLOT, 0.10)
    assert raw_bad["passed"] is False
    assert "false_reject_increased" in raw_bad["hard_failures"]
    assert any(r["metric"] == "normal_reject_rate" for r in raw_bad["regressions"])
    assert raw_bad["candidate_metrics"]["normal_reject_rate"] > 0.0
    assert raw_bad["active_metrics"]["hard_fault_detect_rate"] == 1.0
    assert s3.evolution.registry.active_version(SA01_SLOT) == "POL-SA01-signal_loss_reject_ratio-r1"


def test_candidate_pool_shadow_probe_pass_and_no_effect():
    s = _system()
    out = _eval_policy(s, SA04_SLOT, 4)
    assert out["passed"] is True and out["hard_failures"] == []
    rep = out["report"]
    assert rep["kind"] == "policy" and rep["risk_class"] == "B"
    assert rep["budget"]["spec"] == OFFLINE_BUDGET_NAME
    assert rep["sample_count"] >= 1
    am, cm = rep["active_metrics"], rep["candidate_metrics"]
    assert am["candidate_count"] == 5
    assert cm["candidate_count"] == 4
    assert cm["candidate_count_matches_policy"] == 1.0
    assert cm["within_bounds"] == 1.0
    assert cm["top_candidate_preserved"] == 1.0
    assert 0.0 < cm["decision_agreement"] < 1.0
    assert rep["delta"]["candidate_count"] == -1
    assert any(c.get("type") == "candidate_count_changed" for c in rep["counterexamples"])

    s2 = _system()
    raw_noop = _eval_raw(s2, SA04_SLOT, 5)
    assert raw_noop["passed"] is False
    assert "no_observable_effect" in raw_noop["hard_failures"]

    s3 = _system()
    raw_bad = _eval_raw(s3, SA04_SLOT, 0)
    assert raw_bad["passed"] is False
    assert "candidate_count_mismatch" in raw_bad["hard_failures"]
    assert s3.evolution.registry.active_version(SA04_SLOT) == "POL-SA04-candidate_pool_size-r1"


def test_exploration_quota_shadow_probe_pass_and_no_effect():
    s = _system()
    out = _eval_policy(s, SA05_SLOT, 0.10)
    assert out["passed"] is True and out["hard_failures"] == []
    rep = out["report"]
    assert rep["kind"] == "policy" and rep["risk_class"] == "B"
    assert rep["budget"]["spec"] == OFFLINE_BUDGET_NAME
    assert rep["sample_count"] == 3
    am, cm = rep["active_metrics"], rep["candidate_metrics"]
    assert am["exploration_ratio"] == pytest.approx(0.15)
    assert cm["exploration_ratio"] == pytest.approx(0.10)
    assert am["exploration_tests"] == 15
    assert cm["exploration_tests"] == 10
    assert cm["max_ratio_le_15pct"] == 1.0
    assert cm["window_kind_compliant"] == 1.0
    assert cm["manual_confirm_required"] == 1.0
    assert 0.0 < cm["decision_agreement"] < 1.0
    assert rep["delta"]["exploration_tests"] == -5
    assert any(c.get("probe") for c in rep["counterexamples"])

    s2 = _system()
    raw_noop = _eval_raw(s2, SA05_SLOT, 0.15)
    assert raw_noop["passed"] is False
    assert "no_observable_effect" in raw_noop["hard_failures"]
    assert s2.evolution.registry.active_version(SA05_SLOT) == "POL-SA05-exploration_quota-r1"


def test_citation_top_k_shadow_probe_pass_no_effect_and_budget():
    s = _system()
    out = _eval_policy(s, SA06_SLOT, 4)
    assert out["passed"] is True and out["hard_failures"] == []
    rep = out["report"]
    assert rep["kind"] == "policy" and rep["risk_class"] == "B"
    assert rep["budget"]["spec"] == OFFLINE_BUDGET_NAME
    assert rep["budget"]["calls_limit"] == 4
    assert rep["budget"]["calls"] == 2
    assert rep["sample_count"] == 2
    am, cm = rep["active_metrics"], rep["candidate_metrics"]
    assert am["citation_count"] == 3
    assert cm["citation_count"] == 4
    assert cm["citation_count_matches_policy"] == 1.0
    assert cm["first_citation_preserved"] == 1.0
    assert cm["traceability_rate"] == 1.0
    assert cm["uncertain_when_no_hit"] == 1.0
    assert 0.0 < cm["decision_agreement"] < 1.0
    assert rep["delta"]["citation_count"] == 1
    assert any(c.get("probe") for c in rep["counterexamples"])

    s2 = _system()
    raw_noop = _eval_raw(s2, SA06_SLOT, 3)
    assert raw_noop["passed"] is False
    assert "no_observable_effect" in raw_noop["hard_failures"]
    assert s2.evolution.registry.active_version(SA06_SLOT) == "POL-SA06-knowledge_citation_top_k-r1"


# --------------------------------------------------------------------------- 自动触发 / 人工双签
def test_auto_trigger_new_policy_slot_and_manual_promotion_dual_sign():
    s = _system()
    engine = s.evolution
    for _ in range(99):
        engine.record_feedback("task", task_kind="anomaly", agents=["SA-01"])
    analysis = engine.analyze([SA01_SLOT])[SA01_SLOT]
    assert analysis["related_feedback"] == 99 and analysis["ready"] is False
    assert engine.candidates == {}
    assert engine.registry.active_version(SA01_SLOT) == "POL-SA01-signal_loss_reject_ratio-r1"

    engine.record_feedback("task", task_kind="anomaly", agents=["SA-01"])
    assert len(engine.candidate_order) == 1
    cid = engine.candidate_order[0]
    cand = engine.candidates[cid]
    assert cand.slot_id == SA01_SLOT
    assert cand.proposed_content == pytest.approx(0.22)
    assert cand.candidate_version == "POL-SA01-signal_loss_reject_ratio-r2"
    assert cand.status == "shadow_passed"
    assert cand.eval_report["passed"] is True
    assert cand.eval_report["kind"] == "policy"
    assert cand.promotion == {}
    assert engine.manual_queue == []
    assert engine.registry.active_version(SA01_SLOT) == "POL-SA01-signal_loss_reject_ratio-r1"
    assert engine.auto_trigger_watermarks[SA01_SLOT] == 100
    audits = s.audit.query(action="evolution.auto_triggered")
    assert len(audits) == 1 and audits[0].detail["slot_id"] == SA01_SLOT
    assert s.audit.verify_integrity() is True

    # B 类影子通过后不得自动转正；缺签进入人工队列，双签才可转正
    out = engine.promote(cid)
    assert out["decision"] == "manual_queue"
    assert out["status"] == "queued"
    assert out["risk_class"] == "B"
    assert len(engine.manual_queue) == 1
    assert engine.registry.active_version(SA01_SLOT) == "POL-SA01-signal_loss_reject_ratio-r1"
    partial = engine.promote(cid, approvers=["process"])
    assert partial["decision"] == "manual_queue"
    assert "missing_signers" in partial["detail"]
    assert engine.registry.active_version(SA01_SLOT) == "POL-SA01-signal_loss_reject_ratio-r1"
    accepted = engine.promote(cid, approvers=["process", "production"])
    assert accepted["status"] == "promoted"
    assert accepted["decision"] == "promoted"
    assert accepted["mode"] == "manual_dual_sign"
    assert accepted["approvers"] == ["process", "production"]
    assert engine.registry.active_version(SA01_SLOT) == "POL-SA01-signal_loss_reject_ratio-r2"
    assert engine.manual_queue == []
    assert s.audit.verify_integrity() is True
