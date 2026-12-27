"""自进化注册表：基线槽位、单写者/生命周期分离、保留策略、集合版本与重放。"""
from __future__ import annotations

import copy

import pytest

from wonsor_mas.core.clock import Clock
from wonsor_mas.core.errors import SingleWriterViolation
from wonsor_mas.evolution import (
    POLICY_SLOT_IDS,
    PROMPT_SLOT_IDS,
    SLOT_IDS,
    SLOT_SPECS,
    EvolutionRegistry,
    PolicyRegistry,
    PromptRegistry,
)


def _registry() -> EvolutionRegistry:
    return EvolutionRegistry(Clock())


def test_baseline_slots_and_active_versions():
    reg = _registry()
    assert list(reg.slot_ids()) == list(SLOT_IDS)
    assert len(SLOT_IDS) == 11
    assert len(PROMPT_SLOT_IDS) == 4 and len(POLICY_SLOT_IDS) == 7
    for slot_id in SLOT_IDS:
        spec = SLOT_SPECS[slot_id]
        assert spec.risk_class in ("A", "B")
        rec = reg.active_record(slot_id)
        assert rec["version_id"] == spec.baseline_version_id
        assert rec["status"] == "active"
        assert rec["content"] == spec.default_content
        assert rec["author"] == "SA-05"
    # 提示词槽为 A 类，策略槽为 B 类
    assert all(SLOT_SPECS[s].risk_class == "A" for s in PROMPT_SLOT_IDS)
    assert all(SLOT_SPECS[s].risk_class == "B" for s in POLICY_SLOT_IDS)


def test_single_writer_and_lifecycle_separation():
    reg = _registry()
    slot = "prompt:SA-06:knowledge_qa"
    with pytest.raises(SingleWriterViolation):
        reg.publish_version(slot, "query={query} top={mode_code} {name} root_cause={root_cause} extra", author="SA-06")
    rec = reg.publish_version(slot, "only={query} {mode_code} {name} {root_cause}", author="SA-05")
    assert rec["status"] == "shadow"
    vid = rec["version_id"]
    with pytest.raises(SingleWriterViolation):
        reg.activate(vid, writer="SA-05")
    with pytest.raises(SingleWriterViolation):
        reg.mark_gray(vid, writer="SA-06")
    with pytest.raises(SingleWriterViolation):
        reg.rollback("PRM-SA06-knowledge_qa-r1", writer="SA-04")
    with pytest.raises(SingleWriterViolation):
        reg.retire(vid, writer="SA-05")
    with pytest.raises(SingleWriterViolation):
        reg.reject(vid, writer="SA-06")
    # SA-08 生命周期合法
    assert reg.mark_gray(vid, writer="SA-08", reason="gray")["status"] == "gray"
    assert reg.activate(vid, writer="SA-08", reason="on")["status"] == "active"


def test_activation_rollback_and_previous_active_semantics():
    reg = _registry()
    slot = "policy:SA-08:drift_reject_rate"
    r2 = reg.publish_version(slot, 0.12, author="SA-05")
    assert reg.active_version(slot) == "POL-SA08-drift_reject_rate-r1"
    reg.mark_gray(r2["version_id"], writer="SA-08")
    reg.activate(r2["version_id"], writer="SA-08", reason="promote")
    assert reg.active_version(slot) == r2["version_id"]
    assert reg.status("POL-SA08-drift_reject_rate-r1") == "retired"
    assert reg.previous_active_version(slot) == "POL-SA08-drift_reject_rate-r1"
    change = reg.rollback("POL-SA08-drift_reject_rate-r1", writer="SA-08", reason="bad")
    assert change["from_version"] == r2["version_id"]
    assert change["to_version"] == "POL-SA08-drift_reject_rate-r1"
    assert reg.active_version(slot) == "POL-SA08-drift_reject_rate-r1"
    assert reg.status(r2["version_id"]) == "rolled_back"
    # 回滚后不再指向刚被回滚掉的版本，避免连续自动回滚来回切换
    assert reg.previous_active_version(slot) is None
    with pytest.raises(ValueError):
        reg.rollback("POL-SA08-drift_reject_rate-r1", writer="SA-08")
    with pytest.raises(KeyError):
        reg.rollback("POL-UNKNOWN-r1", writer="SA-08")


def test_retention_keeps_at_most_five_and_protects_active_previous():
    reg = _registry()
    slot = "prompt:SA-03:drift_review"
    versions = []
    for i in range(4):
        rec = reg.publish_version(
            slot, f"alert metric={{metric}} value={{value}} threshold={{threshold}} severity={{severity}} category={{category}} v{i}",
            author="SA-05",
        )
        versions.append(rec["version_id"])
    # 基线(active)+4 影子=5 版，尚无淘汰；激活中间一版，再保留上一现役（基线）
    active_vid = versions[2]
    reg.activate(active_vid, writer="SA-08")
    # 再发布 2 个影子版本，触发淘汰（淘汰不得触及现役与上一现役）
    for i in range(2):
        rec = reg.publish_version(
            slot, f"alert metric={{metric}} value={{value}} threshold={{threshold}} severity={{severity}} category={{category}} extra{i}",
            author="SA-05",
        )
        versions.append(rec["version_id"])
    records = reg.versions(slot)
    retained = [r for r in records if r["status"] != "evicted"]
    evicted = [r for r in records if r["status"] == "evicted"]
    assert len(retained) <= 5
    assert len(evicted) >= 1
    assert reg.active_version(slot) == active_vid
    active_or_prev = {reg.active_version(slot), reg.previous_active_version(slot)}
    assert active_or_prev <= {r["version_id"] for r in retained}


def test_prompt_and_policy_registries_render_active_values():
    reg = _registry()
    prompts = PromptRegistry(reg)
    policies = PolicyRegistry(reg)
    rendered = prompts.render(
        "SA-06", "knowledge_qa",
        query="未熔透", mode_code="FM-001", name="未熔透", root_cause="热输入不足",
    )
    assert rendered.slot_id == "prompt:SA-06:knowledge_qa"
    assert rendered.version_id == "PRM-SA06-knowledge_qa-r1"
    assert len(rendered.template_hash) == 64
    assert "FM-001" in rendered.text and "未熔透" in rendered.text
    assert prompts.template("SA-06", "knowledge_qa") == SLOT_SPECS["prompt:SA-06:knowledge_qa"].default_content
    assert policies.value("policy:SA-08:drift_reject_rate") == 0.15
    assert policies.value("policy:SA-04:verify_tolerance_mm") == 0.2
    assert policies.value("unknown") is None
    assert policies.active_version("policy:SA-08:drift_reject_rate") == "POL-SA08-drift_reject_rate-r1"

    r2 = reg.publish_version(
        "prompt:SA-06:knowledge_qa",
        "请依据出处作答 query={query} top={mode_code} {name} root_cause={root_cause}",
        author="SA-05",
    )
    reg.activate(r2["version_id"], writer="SA-08")
    rendered2 = prompts.render(
        "SA-06", "knowledge_qa",
        query="q", mode_code="FM-001", name="n", root_cause="r",
    )
    assert rendered2.version_id == r2["version_id"]
    assert rendered2.text.startswith("请依据出处作答")
    with pytest.raises(KeyError):
        prompts.render("SA-01", "nope")


def test_set_versions_and_rollback_to_set():
    reg = _registry()
    pset_before = reg.prompt_set_version()
    plset_before = reg.policy_set_version()
    assert pset_before.startswith("PSET-") and plset_before.startswith("PLSET-")
    assert reg.prompt_set_version() == pset_before
    # 改两个提示词槽与一个策略槽
    p2 = reg.publish_version("prompt:SA-06:knowledge_qa", "q={query} {mode_code} {name} {root_cause}", author="SA-05")
    reg.activate(p2["version_id"], writer="SA-08")
    p3 = reg.publish_version("prompt:SA-03:drift_review", "a {metric} {value} {threshold} {severity} {category}", author="SA-05")
    reg.activate(p3["version_id"], writer="SA-08")
    s2 = reg.publish_version("policy:SA-08:drift_reject_rate", 0.18, author="SA-05")
    reg.activate(s2["version_id"], writer="SA-08")
    assert reg.prompt_set_version() != pset_before
    assert reg.policy_set_version() != plset_before

    with pytest.raises(SingleWriterViolation):
        reg.rollback_to_set("prompt", pset_before, writer="SA-05")
    with pytest.raises(KeyError):
        reg.rollback_to_set("prompt", "PSET-unknown", writer="SA-08")

    changes = reg.rollback_to_set("prompt", pset_before, writer="SA-08", reason="bundle")
    assert {c["slot_id"] for c in changes} == {
        "prompt:SA-06:knowledge_qa", "prompt:SA-03:drift_review",
    }
    assert reg.prompt_set_version() == pset_before
    # 策略集合同样可回滚
    reg.rollback_to_set("policy", plset_before, writer="SA-08", reason="bundle")
    assert reg.policy_set_version() == plset_before
    assert reg.active_content("policy:SA-08:drift_reject_rate") == 0.15


def test_export_load_and_event_replay_equivalence():
    reg = _registry()
    p = reg.publish_version("prompt:SA-06:8d_final", "s={seam_id} {verdict} {category} {causes} g", author="SA-05")
    reg.activate(p["version_id"], writer="SA-08")
    state = copy.deepcopy(reg.export_state())

    # 从快照状态恢复
    reg2 = _registry()
    reg2.load_state(state)
    assert reg2.active_version("prompt:SA-06:8d_final") == p["version_id"]
    assert reg2.export_state() == state

    # 从事件重放（registry.create / registry.update）
    reg3 = _registry()
    reg3.apply_record(p)
    reg3.apply_update({
        "slot_id": "prompt:SA-06:8d_final",
        "updates": [
            {**reg.get("PRM-SA06-8d_final-r1"), "status": "retired"},
            {**reg.get(p["version_id"]), "status": "active"},
        ],
        "previous_active": "PRM-SA06-8d_final-r1",
    })
    assert reg3.active_version("prompt:SA-06:8d_final") == p["version_id"]
    assert reg3.status("PRM-SA06-8d_final-r1") == "retired"
    assert reg3.previous_active_version("prompt:SA-06:8d_final") == "PRM-SA06-8d_final-r1"
