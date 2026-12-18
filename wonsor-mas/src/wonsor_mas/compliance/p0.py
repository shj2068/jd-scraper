"""P0 数据接入最小清单：35 项（阻塞 23 项）+ 8 项出口判定。"""
from __future__ import annotations

import copy
from typing import Any

from .sources import load_json

P0_STATUSES = ("未开始", "进行中", "已联通", "已验收")
BLOCKING_LEVEL = "阻塞"

DEFAULT_THRESHOLDS: dict[str, float] = {
    "archive_completeness": 0.95,
    "alignment_p95_ms": 1.0,
    "stratification_ratio": 1.0,
    "calibration_samples": 300,
    "experiment_pairs": 2000,
    "replay_reproduce_rate": 0.90,
}


def load_checklist() -> dict[str, Any]:
    return load_json("p0_checklist")


def items(checklist: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return (checklist or load_checklist())["items"]


def exit_criteria(checklist: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return (checklist or load_checklist())["exit_criteria"]


def blocking_items(checklist: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [i for i in items(checklist) if i.get("blocking_level") == BLOCKING_LEVEL]


def status_summary(checklist: dict[str, Any] | None = None) -> dict[str, int]:
    summary = {s: 0 for s in P0_STATUSES}
    for it in items(checklist):
        st = it.get("status", "未开始")
        summary[st] = summary.get(st, 0) + 1
    return summary


def set_status(checklist: dict[str, Any], item_id: str, status: str, note: str | None = None) -> dict[str, Any]:
    if status not in P0_STATUSES:
        raise ValueError(f"非法 P0 状态: {status}（允许: {P0_STATUSES}）")
    for it in checklist["items"]:
        if it.get("id") == item_id:
            it["status"] = status
            if note is not None:
                it["note"] = note
            return it
    raise KeyError(f"P0 条目不存在: {item_id}")


def blocking_completion(checklist: dict[str, Any] | None = None) -> float:
    blocking = blocking_items(checklist)
    if not blocking:
        return 1.0
    done = sum(1 for i in blocking if i.get("status") == "已验收")
    return round(done / len(blocking), 4)


def evaluate(
    metrics: dict[str, Any],
    *,
    checklist: dict[str, Any] | None = None,
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """按 8 项出口判定评估接入完成度；指标由调用方实测后传入。"""
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    m = dict(metrics or {})
    block_rate = (
        float(m["blocking_completion"])
        if "blocking_completion" in m
        else blocking_completion(checklist)
    )
    rows = [
        {
            "no": 1, "name": "档案完整率", "threshold": "≥95%",
            "measured": m.get("archive_completeness"),
            "passed": m.get("archive_completeness") is not None
            and float(m["archive_completeness"]) >= th["archive_completeness"],
        },
        {
            "no": 2, "name": "时间戳对齐误差", "threshold": "≤1 ms",
            "measured": m.get("alignment_p95_ms"),
            "passed": m.get("alignment_p95_ms") is not None
            and float(m["alignment_p95_ms"]) <= th["alignment_p95_ms"] + 1e-12,
        },
        {
            "no": 3, "name": "标定样本分层齐备性", "threshold": "每层 ≥30 条，覆盖 100%",
            "measured": m.get("stratification_ratio"),
            "passed": m.get("stratification_ratio") is not None
            and float(m["stratification_ratio"]) >= th["stratification_ratio"] - 1e-12,
        },
        {
            "no": 4, "name": "标定样本总量", "threshold": "≥300 条",
            "measured": m.get("calibration_samples"),
            "passed": m.get("calibration_samples") is not None
            and float(m["calibration_samples"]) >= th["calibration_samples"],
        },
        {
            "no": 5, "name": "试验库样本量", "threshold": "≥2000 对",
            "measured": m.get("experiment_pairs"),
            "passed": m.get("experiment_pairs") is not None
            and float(m["experiment_pairs"]) >= th["experiment_pairs"],
        },
        {
            "no": 6, "name": "历史回放复现率", "threshold": "≥90%",
            "measured": m.get("replay_reproduce_rate"),
            "passed": m.get("replay_reproduce_rate") is not None
            and float(m["replay_reproduce_rate"]) >= th["replay_reproduce_rate"],
        },
        {
            "no": 7, "name": "阻塞级条目完成度", "threshold": "100%",
            "measured": block_rate,
            "passed": block_rate >= 1.0 - 1e-12,
        },
        {
            "no": 8, "name": "断链可用性（基线）", "threshold": "通过/不通过",
            "measured": bool(m.get("break_link_ok", False)),
            "passed": bool(m.get("break_link_ok", False)),
        },
    ]
    for r in rows:
        r["conclusion"] = "达标" if r["passed"] else "未达标"
    passed_count = sum(1 for r in rows if r["passed"])
    return {
        "criteria": rows,
        "passed_count": passed_count,
        "total": len(rows),
        "blocking_completion": block_rate,
        "gate_passed": passed_count == len(rows),
        "note": "8 项出口判定全部达标方可判定 P0 数据接入通过",
    }


def fill_checklist(checklist: dict[str, Any], evaluation: dict[str, Any]) -> dict[str, Any]:
    """把评估结果回填到清单副本（不修改原始文件）。"""
    out = copy.deepcopy(checklist)
    by_no = {int(r["no"]): r for r in evaluation.get("criteria", [])}
    for row in out.get("exit_criteria", []):
        hit = by_no.get(int(row.get("no", 0)))
        if hit is None:
            continue
        row["measured"] = hit.get("measured")
        row["conclusion"] = hit.get("conclusion", row.get("conclusion"))
    return out
