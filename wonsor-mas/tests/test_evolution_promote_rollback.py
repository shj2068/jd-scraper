"""转正（令牌/双签/自动转正）、回滚（手动/自动保护/高严重漂移/模型 bundle 联动）。"""
from __future__ import annotations

import pytest

from wonsor_mas.evolution import SLOT_SPECS
from wonsor_mas.runtime.bootstrap import default_bundle
from wonsor_mas.runtime.system import MASSystem

QA_SLOT = "prompt:SA-06:knowledge_qa"
QA_VALID = "请依据出处作答 query={query} top={mode_code} {name} root_cause={root_cause}"
DRIFT_SLOT = "policy:SA-08:drift_reject_rate"
VERIFY_SLOT = "policy:SA-04:verify_tolerance_mm"


def _system(**kwargs) -> MASSystem:
    params = dict(level="L2", seed_demo=True, auto_confirm=True)
    params.update(kwargs)
    return MASSystem(**params)


def _passed_candidate(s: MASSystem, slot_id: str, content, **kwargs) -> tuple[str, dict]:
    cand = s.evolution.create_candidate(slot_id, content, rationale="test", actor="SA-05")
    assert cand["status"] == "created", cand["guard"]
    out = s.evolution.evaluate_candidate(cand["candidate_id"])
    assert out["passed"] is True, out
    return cand["candidate_id"], out


def _promote_qa(s: MASSystem) -> tuple[str, object]:
    cid, _ = _passed_candidate(s, QA_SLOT, QA_VALID)
    tok = s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"),
        subject="prompt", candidate_id=cid, ttl_ms=1_000_000.0,
    )
    res = s.promote_evolution(cid, token=tok)
    assert res["decision"] == "promoted"
    return cid, tok


# --------------------------------------------------------------------------- 人工队列
def test_promote_without_token_queues_candidate_for_manual_review():
    s = _system()
    engine = s.evolution
    cid, _ = _passed_candidate(s, QA_SLOT, QA_VALID)
    res = engine.promote(cid)
    assert res["decision"] == "manual_queue"
    assert res["status"] == "queued"
    assert res["queue"] == "auth_required:evolution_manual_queue"
    assert res["reason"] == "auth_required"
    assert res["detail"] == "missing_token"
    assert res["risk_class"] == "A"
    entry = res["queue_entry"]
    assert entry["candidate_id"] == cid
    assert entry["slot_id"] == QA_SLOT
    assert entry["risk_class"] == "A"
    assert entry["candidate_version"] == cid
    assert entry["base_version"] == "PRM-SA06-knowledge_qa-r1"
    assert entry["required"] == "evolution_token"
    assert entry["reason"] == "missing_token"
    assert entry["status"] == "pending"
    assert entry["delta"] == 1.0
    assert engine.manual_queue == [entry]
    assert engine.get_candidate(cid)["status"] == "queued"
    assert engine.get_candidate(cid)["promotion"]["decision"] == "manual_queue"
    assert engine.get_candidate(cid)["promotion"]["reason"] == "missing_token"
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert s.evolution.registry.status(cid) == "shadow"
    audits = s.audit.query(action="evolution.manual_queue")
    assert len(audits) == 1
    assert audits[0].actor == "SA-08"
    assert audits[0].detail["candidate_id"] == cid
    assert audits[0].detail["queue"] == "auth_required:evolution_manual_queue"
    assert audits[0].detail["reason"] == "missing_token"
    # 重复无令牌转正不产生重复队列项
    res2 = engine.promote(cid)
    assert res2["decision"] == "manual_queue"
    assert len(engine.manual_queue) == 1


def test_invalid_tokens_keep_candidate_in_manual_queue_with_reasons():
    s = _system()
    engine = s.evolution
    cid, _ = _passed_candidate(s, QA_SLOT, QA_VALID)

    # 未知令牌
    res = engine.promote(cid, token="AUTH-NOPE")
    assert res["decision"] == "manual_queue"
    assert res["detail"].startswith("unknown_token:")
    # 主题不匹配（策略令牌用于提示词槽）
    wrong_subject = s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"), subject="policy", candidate_id=cid,
    )
    res = engine.promote(cid, token=wrong_subject)
    assert res["decision"] == "manual_queue"
    assert res["detail"] == "subject_mismatch:policy!=prompt"
    # 候选不匹配
    other_cand = s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"), subject="prompt", candidate_id="CAND-OTHER",
    )
    res = engine.promote(cid, token=other_cand)
    assert res["decision"] == "manual_queue"
    assert res["detail"].startswith("candidate_mismatch:")
    # 越界槽位
    other_slot = s.grant_evolution_token(
        "prompt:SA-06:8d_final", 1.0, ("process", "production"),
        subject="prompt", candidate_id=cid,
    )
    res = engine.promote(cid, token=other_slot)
    assert res["decision"] == "manual_queue"
    assert res["detail"].startswith("out_of_scope:")
    # 幅度不足
    small = s.grant_evolution_token(
        QA_SLOT, 0.5, ("process", "production"), subject="prompt", candidate_id=cid,
    )
    res = engine.promote(cid, token=small)
    assert res["decision"] == "manual_queue"
    assert res["detail"].startswith("exceeds_scope:")
    # 过期
    expired = s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"), subject="prompt",
        candidate_id=cid, ttl_ms=-1.0,
    )
    res = engine.promote(cid, token=expired)
    assert res["decision"] == "manual_queue"
    assert res["detail"] == "expired"

    assert engine.get_candidate(cid)["status"] == "queued"
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert len(engine.manual_queue) == 1
    assert engine.manual_queue[0]["reason"] == "expired"


# --------------------------------------------------------------------------- 转正
def test_preauthorized_token_promotes_prompt_candidate_and_is_idempotent():
    s = _system()
    engine = s.evolution
    cid, _ = _passed_candidate(s, QA_SLOT, QA_VALID)
    tok = s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"),
        subject="prompt", candidate_id=cid, ttl_ms=1_000_000.0,
    )
    res = engine.promote(cid, token=tok)
    assert res["decision"] == "promoted"
    assert res["status"] == "promoted"
    assert res["reason"] == "approved"
    assert res["risk_class"] == "A"
    assert res["from_version"] == "PRM-SA06-knowledge_qa-r1"
    assert res["to_version"] == cid
    assert res["token_id"] == tok.token_id
    assert res["approvers"] == ["process", "production"]
    assert res["subject"] == "prompt"
    assert res["mode"] == "evolution_token"
    assert isinstance(res["at_ms"], float)
    assert s.evolution.registry.active_version(QA_SLOT) == cid
    assert s.evolution.registry.status("PRM-SA06-knowledge_qa-r1") == "retired"
    assert s.evolution.registry.status(cid) == "active"
    assert engine.get_candidate(cid)["status"] == "promoted"
    assert engine.manual_queue == []

    audits = s.audit.query(action="evolution.mark_gray")
    assert len(audits) == 1 and audits[0].actor == "SA-08"
    assert audits[0].detail["mode"] == "evolution_token"
    promoted_audits = s.audit.query(action="evolution.promoted")
    assert len(promoted_audits) == 1
    assert promoted_audits[0].actor == "SA-08"
    assert promoted_audits[0].detail["candidate_id"] == cid
    assert promoted_audits[0].detail["mode"] == "evolution_token"
    assert promoted_audits[0].detail["from_version"] == "PRM-SA06-knowledge_qa-r1"
    assert promoted_audits[0].detail["to_version"] == cid

    # 幂等：已转正候选再次转正不再变更版本
    again = engine.promote(cid)
    assert again["decision"] == "promoted"
    assert again["status"] == "promoted"
    assert again["reason"] == "already_promoted"
    assert again["from_version"] == "PRM-SA06-knowledge_qa-r1"
    assert again["to_version"] == cid
    assert s.evolution.registry.active_version(QA_SLOT) == cid


def test_policy_candidate_requires_dual_sign_or_policy_token():
    s = _system()
    engine = s.evolution
    cid, _ = _passed_candidate(s, DRIFT_SLOT, 0.20)
    # 单签不足
    res = engine.promote(cid, approvers=["process"])
    assert res["decision"] == "manual_queue"
    assert res["detail"] == "missing_signers:['production']"
    assert res["queue_entry"]["required"] == "dual_sign"
    assert res["queue_entry"]["risk_class"] == "B"
    assert s.evolution.registry.active_version(DRIFT_SLOT) == "POL-SA08-drift_reject_rate-r1"
    # 双签通过（人工双签路径）
    res2 = engine.promote(cid, approvers=["process", "production"])
    assert res2["decision"] == "promoted"
    assert res2["status"] == "promoted"
    assert res2["mode"] == "manual_dual_sign"
    assert res2["subject"] == "policy"
    assert res2["token_id"] == ""
    assert res2["approvers"] == ["process", "production"]
    assert res2["from_version"] == "POL-SA08-drift_reject_rate-r1"
    assert res2["to_version"] == cid
    assert s.evolution.registry.active_version(DRIFT_SLOT) == cid
    assert engine.manual_queue == []
    assert s.audit.query(action="evolution.promoted")[-1].detail["mode"] == "manual_dual_sign"


def test_policy_candidate_promoted_by_policy_subject_token():
    s = _system()
    engine = s.evolution
    slot = VERIFY_SLOT
    cid, _ = _passed_candidate(s, slot, 0.22)
    tok = s.grant_evolution_token(
        slot, 0.05, ("process", "production"), subject="policy", candidate_id=cid,
    )
    res = engine.promote(cid, token=tok)
    assert res["decision"] == "promoted"
    assert res["mode"] == "evolution_token"
    assert res["subject"] == "policy"
    assert res["approvers"] == ["process", "production"]
    assert s.evolution.registry.active_version(slot) == cid
    assert s.agents["SA-04"]._verify_tolerance() == pytest.approx(0.22)


# --------------------------------------------------------------------------- 自动转正
def test_auto_promote_requires_pretoken_for_a_and_never_auto_promotes_b():
    s = _system(auto_promote=True)
    engine = s.evolution
    assert engine.auto_promote is True
    for _ in range(30):
        s.submit_knowledge_query("未熔透")
    # 无预授权令牌：自动转正不发生
    tick1 = s.evolution_tick([QA_SLOT])
    assert len(tick1) == 1
    r1 = tick1[0]
    assert r1["status"] == "shadow_passed"
    assert r1["passed"] is True
    assert r1["promotion"] is None
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"

    # 签发未绑定候选的提示词预授权令牌后，下一候选自动转正
    s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"), subject="prompt", ttl_ms=1_000_000_000.0,
    )
    tick2 = s.evolution_tick([QA_SLOT])
    assert len(tick2) == 1
    r2 = tick2[0]
    assert r2["passed"] is True
    assert r2["promotion"] is not None
    assert r2["promotion"]["decision"] == "promoted"
    assert r2["promotion"]["mode"] == "evolution_token"
    landed_id = r2["candidate_id"]
    assert s.evolution.registry.active_version(QA_SLOT) == landed_id
    assert engine.get_candidate(landed_id)["status"] == "promoted"

    # B 类策略即使有预授权令牌也不自动转正
    for _ in range(100):
        engine.record_feedback("task", task_kind="drift", agents=["SA-08"])
    s.grant_evolution_token(
        DRIFT_SLOT, 0.05, ("process", "production"), subject="policy",
        ttl_ms=1_000_000_000.0,
    )
    tick3 = s.evolution_tick([DRIFT_SLOT])
    assert len(tick3) == 1
    r3 = tick3[0]
    assert r3["passed"] is True
    assert r3["promotion"] is None
    assert r3["status"] == "shadow_passed"
    assert s.evolution.registry.active_version(DRIFT_SLOT) == "POL-SA08-drift_reject_rate-r1"
    assert engine.get_candidate(r3["candidate_id"])["status"] == "shadow_passed"


# --------------------------------------------------------------------------- 回滚
def test_rollback_specific_slot_and_all_slots_updates_candidates():
    s = _system()
    engine = s.evolution
    qa_cid, _ = _promote_qa(s)
    drift_cid, _ = _passed_candidate(s, DRIFT_SLOT, 0.20)
    prom = engine.promote(drift_cid, approvers=["process", "production"])
    assert prom["decision"] == "promoted"
    assert s.evolution.registry.active_version(QA_SLOT) == qa_cid
    assert s.evolution.registry.active_version(DRIFT_SLOT) == drift_cid

    with pytest.raises(ValueError):
        engine.rollback(to_version=qa_cid)
    with pytest.raises(KeyError):
        engine.rollback("prompt:SA-99:unknown")

    res = s.rollback_evolution(QA_SLOT, reason="bad_metric")
    assert res["decision"] == "rolled_back"
    assert res["reason"] == "bad_metric"
    assert res["approver"] == "SA-08"
    assert len(res["rolled_back"]) == 1
    ch = res["rolled_back"][0]
    assert ch["slot_id"] == QA_SLOT
    assert ch["from_version"] == qa_cid
    assert ch["to_version"] == "PRM-SA06-knowledge_qa-r1"
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert s.evolution.registry.status(qa_cid) == "rolled_back"
    qa_cand = engine.get_candidate(qa_cid)
    assert qa_cand["status"] == "rolled_back"
    assert qa_cand["promotion"]["rollback_reason"] == "bad_metric"
    assert qa_cand["promotion"]["rolled_back_at_ms"] is not None
    audits = s.audit.query(action="evolution.rollback")
    assert len(audits) == 1
    assert audits[0].actor == "SA-08"
    assert audits[0].detail["slot_id"] == QA_SLOT
    assert audits[0].detail["reason"] == "bad_metric"
    # 已回滚的槽位不再可回滚
    with pytest.raises(ValueError):
        engine.rollback(QA_SLOT)

    # 其余槽位仍可全部回滚
    res_all = s.rollback_evolution(reason="global")
    assert res_all["decision"] == "rolled_back"
    assert {c["slot_id"] for c in res_all["rolled_back"]} == {DRIFT_SLOT}
    assert s.evolution.registry.active_version(DRIFT_SLOT) == "POL-SA08-drift_reject_rate-r1"
    drift_cand = engine.get_candidate(drift_cid)
    assert drift_cand["status"] == "rolled_back"
    assert drift_cand["promotion"]["rollback_reason"] == "global"
    # 再全量回滚为 noop，不写多余审计
    before_audits = len(s.audit.query(action="evolution.rollback"))
    res_noop = s.rollback_evolution(reason="again")
    assert res_noop["decision"] == "noop"
    assert res_noop["rolled_back"] == []
    assert len(s.audit.query(action="evolution.rollback")) == before_audits


def test_guard_after_activate_keeps_or_rolls_back_on_metric_degradation():
    s = _system()
    engine = s.evolution
    cid, _ = _promote_qa(s)

    kept = engine.guard_after_activate({})
    assert kept == {
        "decision": "kept", "triggers": [], "rolled_back": [],
        "reason": "", "slot_id": None, "approver": "SA-08",
    }
    kept2 = engine.guard_after_activate({"primary_metric_drop": 0.01})
    assert kept2["decision"] == "kept"
    assert kept2["triggers"] == []
    assert s.evolution.registry.active_version(QA_SLOT) == cid

    rolled = engine.guard_after_activate(
        {"primary_metric_drop": 0.05, "degraded_rate_increase": 0.0, "budget_exceeded_rate_increase": 0.0},
        slot_id=QA_SLOT,
    )
    assert rolled["decision"] == "rolled_back"
    assert rolled["triggers"] == ["primary_metric_drop"]
    assert rolled["rolled_back"][0]["from_version"] == cid
    assert rolled["rolled_back"][0]["to_version"] == "PRM-SA06-knowledge_qa-r1"
    assert rolled["reason"] == "auto_rollback:primary_metric_drop"
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert engine.get_candidate(cid)["status"] == "rolled_back"
    audits = s.audit.query(action="evolution.auto_rollback")
    assert len(audits) == 1
    assert audits[0].actor == "SA-08"
    assert audits[0].detail["triggers"] == ["primary_metric_drop"]
    assert audits[0].detail["slot_id"] == QA_SLOT
    assert audits[0].detail["reason"] == "auto_rollback:primary_metric_drop"
    # 回滚后再次触发：无可回滚版本时不再变化
    noop = engine.guard_after_activate({"primary_metric_drop": 0.05}, slot_id=QA_SLOT)
    assert noop["decision"] == "kept"
    assert noop["rolled_back"] == []
    assert noop["reason"].startswith("rollback_unavailable:")
    assert len(s.audit.query(action="evolution.auto_rollback")) == 1

    # guardian_frozen 触发另一个槽位的自动回滚
    cid2, _ = _passed_candidate(s, DRIFT_SLOT, 0.20)
    assert engine.promote(cid2, approvers=["process", "production"])["decision"] == "promoted"
    frozen = engine.guard_after_activate({"guardian_frozen": True})
    assert frozen["decision"] == "rolled_back"
    assert "guardian_frozen" in frozen["triggers"]
    assert s.evolution.registry.active_version(DRIFT_SLOT) == "POL-SA08-drift_reject_rate-r1"
    # 无可触发指标时后续为 noop
    noop2 = engine.guard_after_activate({"primary_metric_drop": 0.05})
    assert noop2["decision"] == "noop"
    assert noop2["rolled_back"] == []


def test_high_severity_drift_task_triggers_auto_rollback_of_promoted_prompt():
    s = _system()
    engine = s.evolution
    cid, _ = _promote_qa(s)
    assert s.evolution.registry.active_version(QA_SLOT) == cid
    d = s.submit_drift_alert(alert={
        "alert_id": "AL-HIGH-1", "metric": "bias_mm", "value": 0.2, "threshold": 0.1,
        "severity": "high", "model_version": s.models.active_version(),
    })
    assert d is not None and d.status == "SUCCEEDED"
    assert d.result["alert"]["severity"] == "high"
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert engine.get_candidate(cid)["status"] == "rolled_back"
    auto = s.audit.query(action="evolution.auto_rollback")
    assert len(auto) == 1
    assert "high_severity_drift" in auto[0].detail["triggers"]
    assert s.audit.verify_integrity() is True


def test_model_bundle_rollback_rolls_back_linked_prompt_and_policy_sets():
    s = _system()
    engine = s.evolution
    m1_pset = s.evolution.registry.prompt_set_version()
    m1_plset = s.evolution.registry.policy_set_version()
    assert s.models.active_bundle()["prompt_set_version"] == m1_pset

    qa_cid, _ = _promote_qa(s)
    verify_cid, _ = _passed_candidate(s, VERIFY_SLOT, 0.22)
    assert engine.promote(verify_cid, approvers=["process", "production"])["decision"] == "promoted"
    pset_after = s.evolution.registry.prompt_set_version()
    plset_after = s.evolution.registry.policy_set_version()
    assert pset_after != m1_pset
    assert plset_after != m1_plset

    # 发布并激活引用新集合版本的模型 M2
    s.models.publish(
        default_bundle(
            version="M-20261217-02",
            prompt_set_version=pset_after,
            policy_set_version=plset_after,
        ),
        writer="SA-05",
    )
    s.models.activate("M-20261217-02", writer="SA-08", reason="test")
    assert s.models.active_version() == "M-20261217-02"
    assert s.evolution.registry.active_version(QA_SLOT) == qa_cid
    assert s.evolution.registry.active_version(VERIFY_SLOT) == verify_cid

    # 模型回滚到 M1（旧集合版本）→ 提示词/策略槽按 bundle 引用联动回滚
    s.models.rollback("M-20261217-01", writer="SA-08", reason="model_regression")
    assert s.models.active_version() == "M-20261217-01"
    assert s.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert s.evolution.registry.active_version(VERIFY_SLOT) == "POL-SA04-verify_tolerance_mm-r1"
    assert s.evolution.registry.prompt_set_version() == m1_pset
    assert s.evolution.registry.policy_set_version() == m1_plset
    assert engine.get_candidate(qa_cid)["status"] == "rolled_back"
    assert engine.get_candidate(verify_cid)["status"] == "rolled_back"
    audits = s.audit.query(action="evolution.rollback")
    linked = [a for a in audits if a.detail.get("reason") == "model_bundle_linked_rollback"]
    assert len(linked) >= 2
    assert {a.detail.get("kind") for a in linked} >= {"prompt", "policy"}
    assert s.audit.verify_integrity() is True
