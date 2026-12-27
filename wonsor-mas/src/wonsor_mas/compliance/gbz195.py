"""GB/Z 195—2026 工业智能体自查打分表：45 项（补充 6 项），权重 3 或 2，分值 0–4。

得分率 = Σ(score × weight) / Σ(4 × weight)；等级：A ≥85%，B 70–85%，C 55–70%，D <55%。
GB/Z 195—2026 为指导性技术文件：本自查仅作自评参考，不作符合性判定。
"""
from __future__ import annotations

from typing import Any

from .sources import load_json

DISCLAIMER = "GB/Z 195—2026 为指导性技术文件，本自查仅作自评参考，不作符合性判定。"

GRADE_THRESHOLDS = {"A": 0.85, "B": 0.70, "C": 0.55}


def load_selfcheck() -> dict[str, Any]:
    return load_json("gbz195_selfcheck")


def items() -> list[dict[str, Any]]:
    return load_selfcheck()["items"]


def grade(rate: float) -> str:
    if rate >= GRADE_THRESHOLDS["A"]:
        return "A"
    if rate >= GRADE_THRESHOLDS["B"]:
        return "B"
    if rate >= GRADE_THRESHOLDS["C"]:
        return "C"
    return "D"


def evaluate(
    scores: dict[Any, float],
    *,
    evidence: dict[Any, str] | None = None,
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """按条目自评打分：无证据的条目记 0 分；返回总分、得分率、等级与分模块/分维度汇总。"""
    rows = rows if rows is not None else items()
    ev_norm = {str(k): str(v) for k, v in (evidence or {}).items()}
    sc_norm = {str(k): v for k, v in (scores or {}).items()}
    max_total = sum(float(r["weight"]) * 4.0 for r in rows)
    total = 0.0
    lacks_evidence: list[str] = []
    per_module: dict[str, dict[str, float]] = {}
    per_dimension: dict[str, dict[str, float]] = {}
    for r in rows:
        seq = str(r["seq"])
        raw = sc_norm.get(seq)
        score = 0.0 if raw is None else max(0.0, min(4.0, float(raw)))
        if score > 0 and not ev_norm.get(seq, "").strip():
            lacks_evidence.append(seq)
            score = 0.0
        w = float(r["weight"])
        total += score * w
        for bucket, key in (
            (per_module, str(r.get("module", ""))),
            (per_dimension, str(r.get("dimension", ""))),
        ):
            agg = bucket.setdefault(key, {"earned": 0.0, "max": 0.0, "count": 0.0})
            agg["earned"] += score * w
            agg["max"] += w * 4.0
            agg["count"] += 1.0
    for bucket in (per_module, per_dimension):
        for agg in bucket.values():
            agg["rate"] = round(agg["earned"] / agg["max"], 4) if agg["max"] > 0 else 0.0
    rate = round(total / max_total, 4) if max_total > 0 else 0.0
    return {
        "total_score": round(total, 4),
        "max_score": round(max_total, 4),
        "score_rate": rate,
        "grade": grade(rate),
        "items": len(rows),
        "supplement_items": sum(1 for r in rows if r.get("supplement")),
        "lacks_evidence": lacks_evidence,
        "per_module": per_module,
        "per_dimension": per_dimension,
        "disclaimer": DISCLAIMER,
    }
