"""验收三：审计完整性与可追溯 —— WORM 哈希链、结论四要素（抽 50 条）、统一 trace 键全链留痕。"""
from __future__ import annotations

import dataclasses

from wonsor_mas.contracts import CURRENT_VERSIONS
from wonsor_mas.governance.trace import REQUIRED_ELEMENTS, Conclusion, validate_conclusion
from wonsor_mas.memory.weld_archive import CORE_ARCHIVE_FIELDS


def _run_ok(system, n: int, prefix: str = "TR"):
    for i in range(n):
        t = system.run_observation(
            seam_id=f"{prefix}-{i:03d}", weld_seq=i + 1,
            keyhole_mean_mm=1.2, keyhole_std_mm=0.04,
        )
        assert t is not None and t.status == "SUCCEEDED"
    return system.tasks()


def test_audit_worm_hash_chain_and_fields(system):
    audit = system.audit
    assert audit.retention_years >= 3
    _run_ok(system, 3)
    records = audit.records()
    assert len(records) == audit.count() >= 3
    assert audit.verify_integrity() is True

    # 哈希链：创世 prev_hash 全零，逐条衔接，seq 连续
    assert records[0].prev_hash == "0" * 64
    for i, rec in enumerate(records):
        assert rec.seq == i + 1
        assert len(rec.record_hash) == 64
        assert rec.actor and rec.action and rec.contract_version
        assert isinstance(rec.executed_at_ms, (int, float))
        if i > 0:
            assert rec.prev_hash == records[i - 1].record_hash

    # 只追加：无修改/删除接口，读取返回副本
    assert not any(hasattr(audit, name) for name in ("delete", "remove", "update", "truncate"))
    again = audit.records()
    again[0] = dataclasses.replace(again[0], action="tampered-in-copy")
    assert audit.records()[0].action == records[0].action

    # 篡改任意一条记录 → 哈希链校验失败；还原后恢复通过
    tampered = dataclasses.replace(records[1], detail={"tampered": True})
    audit._records[1] = tampered
    try:
        assert audit.verify_integrity() is False
    finally:
        audit._records[1] = records[1]
    assert audit.verify_integrity() is True


def test_fifty_judgement_conclusions_have_four_elements(system):
    _run_ok(system, 50)
    concs = system.archive.judgement_conclusions()
    assert len(concs) == 50

    for idx, row in enumerate(concs[:50]):
        c = row["conclusion"]
        assert c is not None, row["seam_id"]
        for key in REQUIRED_ELEMENTS:
            assert c[key] not in (None, ""), (row["seam_id"], key)
        assert c["producer"] == "SA-02"
        assert c["contract_version"] == f"weld.result/{CURRENT_VERSIONS['weld.result']}"
        assert isinstance(c["executed_at_ms"], (int, float)) and c["executed_at_ms"] > 0
        assert c["evidence_id"]
        assert row["seam_id"] in c["trace_key"]
        # 四要素校验器通过
        concl = Conclusion(
            producer=c["producer"], contract_version=c["contract_version"],
            evidence_id=c["evidence_id"], executed_at_ms=c["executed_at_ms"],
            trace_key=c["trace_key"], payload=c.get("payload", {}),
        )
        validate_conclusion(concl)
        assert c["payload"]["verdict"] == "OK"
        assert c["payload"]["seam_id"] == row["seam_id"]


def test_every_task_trace_key_returns_audit_chain(system):
    tok = system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )
    system.run_observation(seam_id="TK-1", keyhole_mean_mm=1.2, keyhole_std_mm=0.04)
    system.run_observation(seam_id="TK-2", keyhole_mean_mm=0.85, keyhole_std_mm=0.04, auth_token=tok)
    system.submit_knowledge_query("未熔透 熔深不足")

    tasks = system.tasks()
    assert {t.event_type for t in tasks} == {"weld.result", "judgement.ng", "knowledge.query"}
    for t in tasks:
        recs = system.audit.query(trace_key=t.trace_key)
        actions = [r.action for r in recs]
        assert "orchestrator.task.started" in actions, (t.event_type, actions)
        assert ("orchestrator.task.completed" in actions) or ("orchestrator.task.degraded" in actions)
        assert all(r.trace_key == t.trace_key for r in recs)
        assert t.audit_ids, "任务应记录自身审计序号"
        for seq in t.audit_ids:
            rec = system.audit.by_seq(seq)
            assert rec is not None and rec.trace_key == t.trace_key
            assert rec.actor == "SA-ORCH"
        prefix = f"{t.seam_id}|" if t.seam_id else "NO-SEAM|"
        assert t.trace_key.startswith(prefix)

    # NG 缝：SA-07 门控决策与工具调用也挂在同一 trace 键下
    ng_task = next(t for t in tasks if t.event_type == "weld.result" and t.result.get("verdict") == "NG")
    actions = {r.action for r in system.audit.query(trace_key=ng_task.trace_key)}
    assert {"gates.decision", "tool.invoke"} <= actions
    gate_recs = system.audit.query(actor="SA-07", action="gates.decision", trace_key=ng_task.trace_key)
    assert gate_recs
    assert gate_recs[0].contract_version.startswith("param.applied/")
    assert gate_recs[0].detail.get("allowed") is True


def test_archive_field_completeness_core_fields(system):
    _run_ok(system, 1, prefix="FC")
    comp = system.archive.field_completeness("FC-000")
    assert set(comp) == set(CORE_ARCHIVE_FIELDS)
    assert len(CORE_ARCHIVE_FIELDS) == 12
    missing = [k for k, ok in comp.items() if not ok]
    assert missing == ["attribution"]          # OK 缝无归因，其余 11 项齐备
    assert sum(comp.values()) == 11

    tok = system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )
    t = system.run_observation(
        seam_id="FC-NG", keyhole_mean_mm=0.85, keyhole_std_mm=0.04, auth_token=tok,
    )
    assert t.result.get("attribution") is not None
    comp_ng = system.archive.field_completeness("FC-NG")
    assert set(comp_ng) == set(CORE_ARCHIVE_FIELDS)
    assert sum(comp_ng.values()) >= 11
