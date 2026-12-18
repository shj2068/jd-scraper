"""验收一：契约一致性（表 5-2 十个契约、版本兼容规则、信封完整性）。"""
from __future__ import annotations

import pytest

from wonsor_mas.contracts import (
    CONTRACTS,
    CURRENT_VERSIONS,
    ChangeKind,
    ContractRegistry,
    ValidationReport,
    make_message,
)
from wonsor_mas.core.errors import ContractViolationError

EXPECTED_VERSIONS = {
    "weld.result": "1.2",
    "param.suggest": "1.1",
    "param.applied": "1.1",
    "verify.done": "1.0",
    "audit.record": "1.0",
    "tool.invoke": "2.0",
    "drift.alert": "1.0",
    "calibration.done": "1.0",
    "knowledge.query": "1.0",
    "knowledge.answer": "1.0",
}


def _weld_v12_payload() -> dict:
    return {
        "seam_id": "WO-1#SN-1#1",
        "penetration_mm": 1.21,
        "verdict": "OK",
        "confidence": 0.93,
        "ci_low_mm": 1.18,
        "ci_high_mm": 1.24,
        "model_version": "M-20261217-01",
        "rejected": False,
        "bias_mm": 0.01,
        "sensor_health": 1.0,
        "threshold_version": "TH-1.0",
    }


def test_current_versions_match_table_5_2():
    assert CURRENT_VERSIONS == EXPECTED_VERSIONS
    assert set(CONTRACTS) == set(EXPECTED_VERSIONS)
    for name, ver in EXPECTED_VERSIONS.items():
        assert CONTRACTS[name].current_version == ver
        assert ver in CONTRACTS[name].versions


def test_validate_weld_result_v12_and_backward_compat():
    reg = ContractRegistry()
    msg = make_message("weld.result", "1.2", _weld_v12_payload(),
                       producer="SA-02", trace_key="t-1")
    report = reg.validate(msg)
    assert isinstance(report, ValidationReport)
    assert report.contract == "weld.result" and report.version == "1.2"
    assert report.unknown_fields == []

    # v1.0 只要求 1.0 引入的字段：旧版消息仍可被注册表接受（1.x 双向兼容）
    old = make_message(
        "weld.result", "1.0",
        {"seam_id": "S1", "penetration_mm": 1.2, "verdict": "OK"},
        producer="SA-02", trace_key="t-1",
    )
    assert reg.validate(old).version == "1.0"
    assert reg.cross_major_compatible("weld.result", "1.1", "1.2")
    # 旧客户端只读取自己认识的字段，忽略新增字段
    view = reg.old_client_view(msg, "1.0")
    assert set(view) == {"seam_id", "penetration_mm", "verdict"}


def test_validate_rejects_missing_required_unknown_version_and_contract():
    reg = ContractRegistry()
    # 缺必填（v1.2 要求 confidence / bias_mm 等）
    with pytest.raises(ContractViolationError):
        reg.validate(make_message("weld.result", "1.2", {"seam_id": "S1"},
                                  producer="SA-02", trace_key="t"))
    # 未知版本
    with pytest.raises(ContractViolationError):
        reg.validate(make_message("weld.result", "9.9", _weld_v12_payload(),
                                  producer="SA-02", trace_key="t"))
    # 未知契约
    with pytest.raises(ContractViolationError):
        reg.validate(make_message("no.such.contract", "1.0", {},
                                  producer="X", trace_key="t"))


def test_unknown_fields_are_reported_not_fatal():
    reg = ContractRegistry()
    payload = _weld_v12_payload()
    payload["future_field"] = 42
    report = reg.validate(make_message("weld.result", "1.2", payload,
                                       producer="SA-02", trace_key="t"))
    assert report.unknown_fields == ["future_field"]


def test_tool_invoke_coexist_90_days():
    spec = CONTRACTS["tool.invoke"]
    assert spec.coexist_days == 90
    assert spec.versions == ("1.0", "2.0")
    reg = ContractRegistry()
    # 2.0 与 1.0 同在支持窗口（保留两个大版本）
    assert reg.cross_major_compatible("tool.invoke", "1.0", "2.0")
    # 1.0 不要求 2.0 新增字段 tool_version
    reg.validate(make_message(
        "tool.invoke", "1.0",
        {"tool_name": "simulation_preview", "caller": "SA-04",
         "arguments": {}, "timeout_ms": 300},
        producer="SA-04", trace_key="t",
    ))


def test_change_review_rules():
    reg = ContractRegistry()
    # 增量变更（新增可选字段）必须升次版本
    ok = reg.assert_change("weld.result", "1.1", "1.2",
                           [ChangeKind.ADD_OPTIONAL_FIELD])
    assert ok["ok"] and ok["action"] == "minor_bump"
    # 未升次版本 → 违规
    with pytest.raises(ContractViolationError):
        reg.assert_change("weld.result", "1.2", "1.2",
                          [ChangeKind.ADD_OPTIONAL_FIELD])
    # 破坏性变更未升主版本 → 违规
    with pytest.raises(ContractViolationError):
        reg.assert_change("weld.result", "1.2", "1.3",
                          [ChangeKind.REMOVE_FIELD])
    # 破坏性变更升主版本 → 允许
    major = reg.assert_change("weld.result", "1.2", "2.0",
                              [ChangeKind.CHANGE_SEMANTICS])
    assert major["action"] == "major_bump"
    # 未声明任何变更 → 违规
    with pytest.raises(ContractViolationError):
        reg.assert_change("weld.result", "1.2", "1.3", [])


def test_audit_record_contract_is_append_only_fields():
    spec = CONTRACTS["audit.record"]
    names = [f.name for f in spec.fields]
    assert names[:4] == ["actor", "action", "trace_key", "evidence_id"]
    assert spec.versions == ("1.0",)


def test_envelope_roundtrip_carries_trace_and_idempotency():
    msg = make_message(
        "knowledge.answer", "1.0",
        {"answer": "带出处回答", "certain": True, "citations": []},
        producer="SA-06", trace_key="seam|task", seam_id="seam", task_id="task",
        created_at_ms=123.0, idempotency_key="knowledge.answer:1", evidence_id="EV-1",
    )
    d = msg.to_dict()
    back = type(msg).from_dict(d)
    assert back.contract == "knowledge.answer" and back.version == "1.0"
    assert back.trace_key == "seam|task"
    assert back.idempotency_key == "knowledge.answer:1"
    assert back.evidence_id == "EV-1"
    assert back.message_id == msg.message_id
    # 每条消息自动携带唯一 message_id
    other = make_message("knowledge.answer", "1.0",
                         {"answer": "x", "certain": False, "citations": []},
                         producer="SA-06", trace_key="t")
    assert other.message_id != msg.message_id


def test_all_contracts_accept_valid_samples_via_registry():
    """十个契约各构造一条符合当前版本的最小消息，注册表全部校验通过。"""
    reg = ContractRegistry()
    samples = {
        "weld.result": _weld_v12_payload(),
        "param.suggest": {
            "seam_id": "S", "params": {}, "changes": {}, "basis": "rs",
            "worst_consequence": "none", "suggested_level": "L2", "change_seq": 1,
        },
        "param.applied": {
            "seam_id": "S", "params": {}, "readback_ok": True,
            "effective_at_ms": 1.0, "change_seq": 1, "readback_status_code": "OK",
        },
        "verify.done": {
            "seam_id": "S", "predicted_mm": 1.2, "measured_mm": 1.21,
            "converged": True, "recommendation": "保留",
        },
        "audit.record": {
            "actor": "SA-07", "action": "gates.decision", "trace_key": "t",
            "evidence_id": "EV", "contract_version": "audit.record/1.0",
            "executed_at_ms": 1.0, "detail": {},
        },
        "tool.invoke": {
            "tool_name": "simulation_preview", "caller": "SA-04",
            "arguments": {}, "timeout_ms": 300, "tool_version": "2.0",
        },
        "drift.alert": {
            "alert_id": "D1", "metric": "reject_rate", "value": 0.2,
            "threshold": 0.1, "window": "1h", "severity": "medium",
            "model_version": "M1",
        },
        "calibration.done": {
            "calibration_id": "C1", "material": "aluminum", "thickness_mm": 1.5,
            "joint_type": "butt", "sample_count": 300, "model_version": "M2",
            "metrics": {},
        },
        "knowledge.query": {"query": "未熔透", "requester": "operator"},
        "knowledge.answer": {"answer": "x", "certain": False, "citations": []},
    }
    assert set(samples) == set(CURRENT_VERSIONS)
    for contract, payload in samples.items():
        msg = make_message(contract, CURRENT_VERSIONS[contract], payload,
                           producer="TEST", trace_key="t")
        report = reg.validate(msg)
        assert report.contract == contract
