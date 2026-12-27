"""RFI 答复裁定记录：24 项（D0 阻塞 9 项），裁定四值：采纳 / 部分采纳 / 不采纳 / 未回复。"""
from __future__ import annotations

from typing import Any

from .sources import load_json

VERDICTS = ("采纳", "部分采纳", "不采纳", "未回复")
STATUSES = ("待回复", "已回复", "已裁定", "已闭环")
ACCEPTED = ("采纳", "部分采纳")
D0_STAGE = "D0"


def load_records() -> dict[str, Any]:
    return load_json("rfi_records")


def items(records: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return (records or load_records())["items"]


def d0_items(records: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [r for r in items(records) if r.get("blocking_stage") == D0_STAGE]


def adjudicate(
    record: dict[str, Any],
    *,
    reply_summary: str = "",
    evidence: str = "",
    verdict: str | None = None,
    reason: str = "",
    owner: str = "",
    deadline: str = "",
) -> dict[str, Any]:
    """裁定一条 RFI：无证据一律记“未回复”；有证据必须给出四值之一（不能是未回复）。"""
    ev = (evidence or "").strip()
    if not ev:
        v = "未回复"
        status = "待回复"
    else:
        if verdict is None:
            raise ValueError("有答复证据时必须给出裁定值：采纳/部分采纳/不采纳")
        if verdict not in ("采纳", "部分采纳", "不采纳"):
            raise ValueError(f"非法裁定值: {verdict}（允许: 采纳/部分采纳/不采纳）")
        v = verdict
        status = "已裁定"
    record["reply_summary"] = reply_summary
    record["evidence"] = ev
    record["verdict"] = v
    record["status"] = status
    if reason:
        record["reason"] = reason
    if owner:
        record["owner"] = owner
    if deadline:
        record["deadline"] = deadline
    return record


def apply_revision(
    record: dict[str, Any],
    note: str,
    *,
    verdict: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """修订只追加 revision_note，不覆盖历史修订记录。"""
    text = (note or "").strip()
    if not text:
        raise ValueError("修订说明不能为空")
    prev = str(record.get("revision_note") or "").strip()
    record["revision_note"] = f"{prev}；{text}" if prev else text
    if verdict is not None:
        if verdict not in VERDICTS:
            raise ValueError(f"非法裁定值: {verdict}")
        record["verdict"] = verdict
    if reason is not None:
        record["reason"] = reason
    if record.get("verdict") in ACCEPTED and record.get("status") in ("待回复", "已回复"):
        record["status"] = "已裁定"
    return record


def summary(records: dict[str, Any] | None = None) -> dict[str, Any]:
    rows = items(records)
    verdict_counts = {v: 0 for v in VERDICTS}
    stage_counts: dict[str, int] = {}
    for r in rows:
        v = r.get("verdict", "未回复")
        verdict_counts[v] = verdict_counts.get(v, 0) + 1
        st = r.get("blocking_stage", "")
        stage_counts[st] = stage_counts.get(st, 0) + 1
    return {
        "total": len(rows),
        "verdict_counts": verdict_counts,
        "stage_counts": stage_counts,
        "d0_total": stage_counts.get(D0_STAGE, 0),
    }


def d0_gate(records: dict[str, Any] | None = None) -> dict[str, Any]:
    d0 = d0_items(records)
    unresolved = [r["id"] for r in d0 if r.get("verdict") not in ACCEPTED]
    return {
        "stage": D0_STAGE,
        "total": len(d0),
        "resolved": len(d0) - len(unresolved),
        "unresolved": unresolved,
        "passed": len(unresolved) == 0,
        "rule": "D0 阻塞项须全部裁定为 采纳/部分采纳 方可进入下一阶段",
    }
