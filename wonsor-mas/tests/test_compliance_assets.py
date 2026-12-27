"""合规与数据接入资产：P0 最小清单（35 项）、RFI 裁定记录（24 项）、GB/Z 195 自查打分表（45 项）。"""
from __future__ import annotations

import copy

import pytest

from wonsor_mas.compliance import gbz195, p0, rfi

PASSING_METRICS = {
    "archive_completeness": 0.96,
    "alignment_p95_ms": 0.5,
    "stratification_ratio": 1.0,
    "calibration_samples": 320,
    "experiment_pairs": 2000,
    "replay_reproduce_rate": 0.92,
    "blocking_completion": 1.0,
    "break_link_ok": True,
}


# --------------------------------------------------------------------------- P0 数据接入最小清单
def test_p0_checklist_structure_and_status_ops():
    checklist = p0.load_checklist()
    assert len(p0.items(checklist)) == 35
    assert len(p0.blocking_items(checklist)) == 23
    assert len(p0.exit_criteria(checklist)) == 8
    assert p0.P0_STATUSES == ("未开始", "进行中", "已联通", "已验收")
    assert p0.status_summary(checklist) == {"未开始": 35, "进行中": 0, "已联通": 0, "已验收": 0}
    assert p0.blocking_completion(checklist) == 0.0

    work = copy.deepcopy(checklist)
    it = p0.set_status(work, "A-01", "已联通", note="MES REST 已联通")
    assert it["status"] == "已联通" and it["note"] == "MES REST 已联通"
    assert p0.status_summary(work)["已联通"] == 1
    assert p0.blocking_completion(work) == 0.0
    blocking_first = p0.blocking_items(work)[0]["id"]
    p0.set_status(work, blocking_first, "已验收")
    assert p0.blocking_completion(work) == pytest.approx(1 / 23, abs=1e-4)
    with pytest.raises(ValueError):
        p0.set_status(work, "A-01", "瞎写状态")
    with pytest.raises(KeyError):
        p0.set_status(work, "ZZ-99", "已联通")
    assert checklist["items"][0]["status"] == "未开始"


def test_p0_blocking_completion_reaches_one_and_evaluate_gate():
    checklist = p0.load_checklist()
    work = copy.deepcopy(checklist)
    for it in p0.blocking_items(work):
        p0.set_status(work, it["id"], "已验收")
    assert p0.blocking_completion(work) == 1.0
    assert p0.status_summary(work)["已验收"] == 23

    ok = p0.evaluate(PASSING_METRICS)
    assert ok["passed_count"] == 8 and ok["total"] == 8
    assert ok["gate_passed"] is True
    assert ok["blocking_completion"] == 1.0
    assert all(r["conclusion"] == "达标" for r in ok["criteria"])
    assert [r["no"] for r in ok["criteria"]] == list(range(1, 9))
    assert "8 项出口判定全部达标" in ok["note"]

    bad = p0.evaluate({
        "archive_completeness": 0.90, "alignment_p95_ms": 1.5, "stratification_ratio": 0.8,
        "calibration_samples": 100, "experiment_pairs": 1500, "replay_reproduce_rate": 0.85,
        "blocking_completion": 0.5, "break_link_ok": False,
    })
    assert bad["passed_count"] == 0 and bad["gate_passed"] is False
    assert all(r["conclusion"] == "未达标" for r in bad["criteria"])

    empty = p0.evaluate({})
    assert empty["passed_count"] == 0 and empty["gate_passed"] is False
    assert empty["criteria"][0]["measured"] is None

    custom = p0.evaluate({**PASSING_METRICS, "archive_completeness": 0.94},
                         thresholds={"archive_completeness": 0.93})
    assert custom["passed_count"] == 8


def test_p0_fill_checklist_copies_without_mutating_source():
    checklist = p0.load_checklist()
    before = copy.deepcopy(checklist)
    evaluation = p0.evaluate(PASSING_METRICS)
    filled = p0.fill_checklist(checklist, evaluation)
    assert checklist == before
    assert filled is not checklist
    assert filled["exit_criteria"][0]["measured"] == 0.96
    assert filled["exit_criteria"][0]["conclusion"] == "达标"
    assert all(r["conclusion"] == "达标" for r in filled["exit_criteria"])
    assert "measured" in filled["exit_criteria"][7]


# --------------------------------------------------------------------------- RFI 答复裁定记录
def test_rfi_records_structure_and_d0_items():
    records = rfi.load_records()
    rows = rfi.items(records)
    assert len(rows) == 24
    assert rfi.VERDICTS == ("采纳", "部分采纳", "不采纳", "未回复")
    assert rfi.STATUSES == ("待回复", "已回复", "已裁定", "已闭环")
    d0 = rfi.d0_items(records)
    assert len(d0) == 9
    assert [r["id"] for r in d0] == [
        "Q-01", "Q-02", "Q-03", "Q-04", "Q-07", "Q-08", "Q-20", "Q-22", "Q-23",
    ]
    s = rfi.summary(records)
    assert s["total"] == 24 and s["d0_total"] == 9
    assert s["verdict_counts"] == {"采纳": 0, "部分采纳": 0, "不采纳": 0, "未回复": 24}
    assert s["stage_counts"] == {"D0": 9, "D1": 9, "D2": 6}
    gate = rfi.d0_gate(records)
    assert gate["total"] == 9 and gate["resolved"] == 0
    assert gate["unresolved"] == [r["id"] for r in d0]
    assert gate["passed"] is False
    assert "D0 阻塞项须全部裁定" in gate["rule"]


def test_rfi_adjudicate_rules():
    base = copy.deepcopy(rfi.items()[0])
    rec = copy.deepcopy(base)
    out = rfi.adjudicate(rec, reply_summary="暂未回复")
    assert out["verdict"] == "未回复" and out["status"] == "待回复"
    assert out["evidence"] == "" and out["reply_summary"] == "暂未回复"

    rec2 = copy.deepcopy(base)
    out2 = rfi.adjudicate(
        rec2, reply_summary="已提供通道清单", evidence="附件 传感清单 v2.pdf",
        verdict="采纳", reason="清单齐全", owner="张工", deadline="2026-12-20",
    )
    assert out2["verdict"] == "采纳" and out2["status"] == "已裁定"
    assert out2["evidence"] == "附件 传感清单 v2.pdf"
    assert out2["owner"] == "张工" and out2["deadline"] == "2026-12-20"
    assert out2["reason"] == "清单齐全"

    with pytest.raises(ValueError):
        rfi.adjudicate(copy.deepcopy(base), evidence="有证据但无裁定")
    with pytest.raises(ValueError):
        rfi.adjudicate(copy.deepcopy(base), evidence="有证据", verdict="瞎填")
    with pytest.raises(ValueError):
        rfi.adjudicate(copy.deepcopy(base), evidence="有证据", verdict="未回复")


def test_rfi_apply_revision_appends_only():
    rec = copy.deepcopy(rfi.items()[0])
    rfi.apply_revision(rec, "第一次修订：补充量程", verdict="部分采纳", reason="仅提供量程")
    assert rec["revision_note"] == "第一次修订：补充量程"
    assert rec["verdict"] == "部分采纳" and rec["status"] == "已裁定"
    assert rec["reason"] == "仅提供量程"
    rfi.apply_revision(rec, "第二次修订：补充分辨率")
    assert rec["revision_note"] == "第一次修订：补充量程；第二次修订：补充分辨率"
    assert rec["verdict"] == "部分采纳"

    rec_reject = copy.deepcopy(rfi.items()[1])
    rfi.apply_revision(rec_reject, "暂不提供", verdict="不采纳")
    assert rec_reject["verdict"] == "不采纳"
    assert rec_reject["status"] == "待回复"

    with pytest.raises(ValueError):
        rfi.apply_revision(copy.deepcopy(rfi.items()[0]), "   ")
    with pytest.raises(ValueError):
        rfi.apply_revision(copy.deepcopy(rfi.items()[0]), "非法裁定值", verdict="瞎填")


def test_rfi_d0_gate_resolves_only_with_accepted_verdicts():
    records = copy.deepcopy(rfi.load_records())
    for row in rfi.d0_items(records):
        rfi.adjudicate(
            row, reply_summary="已答复", evidence=f"答复证据-{row['id']}", verdict="采纳",
        )
    gate = rfi.d0_gate(records)
    assert gate["resolved"] == 9 and gate["unresolved"] == [] and gate["passed"] is True
    s = rfi.summary(records)
    assert s["verdict_counts"]["采纳"] == 9 and s["verdict_counts"]["未回复"] == 15

    records2 = copy.deepcopy(rfi.load_records())
    first = rfi.d0_items(records2)[0]
    rfi.adjudicate(first, evidence="证据", verdict="不采纳", reason="不满足需求")
    gate2 = rfi.d0_gate(records2)
    assert gate2["passed"] is False
    assert gate2["resolved"] == 0
    assert "Q-01" in gate2["unresolved"]


# --------------------------------------------------------------------------- GB/Z 195 自查打分表
def test_gbz195_items_weights_and_grade_thresholds():
    rows = gbz195.items()
    assert len(rows) == 45
    assert sum(1 for r in rows if r.get("supplement")) == 6
    assert {float(r["weight"]) for r in rows} == {2.0, 3.0}
    assert gbz195.GRADE_THRESHOLDS == {"A": 0.85, "B": 0.70, "C": 0.55}
    assert gbz195.grade(0.85) == "A" and gbz195.grade(0.8499) == "B"
    assert gbz195.grade(0.70) == "B" and gbz195.grade(0.6999) == "C"
    assert gbz195.grade(0.55) == "C" and gbz195.grade(0.5499) == "D"
    assert "指导性技术文件" in gbz195.DISCLAIMER
    assert "不作符合性判定" in gbz195.DISCLAIMER


def test_gbz195_evaluate_full_marks_with_evidence():
    rows = gbz195.items()
    all_scores = {str(r["seq"]): 4 for r in rows}
    all_evidence = {str(r["seq"]): f"证据-{r['seq']}" for r in rows}
    res = gbz195.evaluate(all_scores, evidence=all_evidence)
    assert res["items"] == 45 and res["supplement_items"] == 6
    assert res["total_score"] == res["max_score"] == 424.0
    assert res["score_rate"] == 1.0
    assert res["grade"] == "A"
    assert res["lacks_evidence"] == []
    assert res["disclaimer"] == gbz195.DISCLAIMER
    modules = {r["module"] for r in rows}
    dims = {r["dimension"] for r in rows}
    assert set(res["per_module"]) == modules
    assert set(res["per_dimension"]) == dims
    assert all(abs(agg["rate"] - 1.0) < 1e-9 for agg in res["per_module"].values())
    assert all(abs(agg["rate"] - 1.0) < 1e-9 for agg in res["per_dimension"].values())
    assert sum(int(v["count"]) for v in res["per_module"].values()) == 45


def test_gbz195_evaluate_missing_evidence_and_clamping():
    rows = gbz195.items()
    no_evidence = gbz195.evaluate({str(r["seq"]): 4 for r in rows})
    assert no_evidence["total_score"] == 0.0
    assert no_evidence["score_rate"] == 0.0
    assert no_evidence["grade"] == "D"
    assert len(no_evidence["lacks_evidence"]) == 45

    partial = gbz195.evaluate({"1": 4, "2": 3}, evidence={"1": "有出处"})
    # 条目 2 无证据被清零；条目 1 权重 3.0
    assert partial["total_score"] == 12.0
    assert partial["lacks_evidence"] == ["2"]
    assert partial["score_rate"] == pytest.approx(12.0 / 424.0, abs=1e-4)

    high = gbz195.evaluate({"1": 9}, evidence={"1": "x"})
    assert high["total_score"] == 12.0
    low = gbz195.evaluate({"1": -2}, evidence={"1": "x"})
    assert low["total_score"] == 0.0
    zero_with_evidence = gbz195.evaluate({"1": 0}, evidence={})
    assert zero_with_evidence["lacks_evidence"] == []
