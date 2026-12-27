"""HMI 状态快照构建器：把系统当前可观测信息整理为纯 JSON 安全的状态对象。

只读系统现有对象（编排器/总线/审计/进化/产线替身），不做任何写入；
所有长列表按新到旧截断，长字符串与深层结构压缩，保证 SSE 推送载荷可控。
"""
from __future__ import annotations

import dataclasses
import math
from typing import Any

from ..core.clock import Clock
from ..governance.permissions import LEVEL_SEMANTICS
from ..governance.redlines import (
    BIAS_LIMIT_MM, CUMULATIVE_OFFSET_LIMIT_PCT, OFFLINE_ONLY_AGENTS, PCT_DIMS,
    cumulative_offsets,
)
from ..runtime.system import AGENT_IDS

MAX_SEAMS = 60
MAX_TASKS = 40
MAX_AUDIT = 80
MAX_MESSAGES = 30
MAX_CANDIDATES = 20
MAX_EVENTS = 12

DEFAULT_SESSION_META: dict[str, Any] = {
    "sim_running": False,
    "sim_interval_ms": 1000.0,
    "sim_ticks": 0,
    "sim_seams": 0,
    "auto_confirm": True,
    "closed": False,
    "last_error": "",
}


# ---------------------------------------------------------------------- 清洗与压缩
def _clean(value: Any, depth: int = 0) -> Any:
    """递归转为 JSON 安全值：有限数/布尔/字符串/字典/列表，其余截断或转字符串。"""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if depth > 14:
        return None
    if isinstance(value, dict):
        return {str(k): _clean(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_clean(v, depth + 1) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _clean(
            {f.name: getattr(value, f.name) for f in dataclasses.fields(value)},
            depth + 1,
        )
    if hasattr(value, "to_dict"):
        try:
            return _clean(value.to_dict(), depth + 1)
        except Exception:  # noqa: BLE001 - 展示层不得因对象异常中断
            return str(value)
    if hasattr(value, "item"):
        try:
            return _clean(value.item(), depth + 1)
        except Exception:  # noqa: BLE001
            pass
    return str(value)


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len] + "…"


def _compact(value: Any, *, max_str: int = 160, max_items: int = 8,
             depth: int = 3) -> Any:
    """压缩深层对象：截断字符串/列表/字典，保持 JSON 安全。"""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _truncate(value, max_str)
    if depth <= 0:
        if isinstance(value, dict):
            return _truncate(str({k: value[k] for k in list(value)[:3]}), max_str)
        if isinstance(value, (list, tuple, set)):
            return _truncate(str(list(value)[:3]), max_str)
        return _truncate(str(value), max_str)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        items = list(value.items())
        for key, item in items[:max_items]:
            out[str(key)] = _compact(
                item, max_str=max_str, max_items=max_items, depth=depth - 1,
            )
        if len(items) > max_items:
            out["_truncated_keys"] = len(items) - max_items
        return out
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
        out_list = [
            _compact(v, max_str=max_str, max_items=max_items, depth=depth - 1)
            for v in seq[:max_items]
        ]
        if len(seq) > max_items:
            out_list.append(f"…(+{len(seq) - max_items})")
        return out_list
    return _truncate(str(value), max_str)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    return None


def _round(value: Any, digits: int = 4) -> float | None:
    f = _num(value)
    return round(f, digits) if f is not None else None


# ---------------------------------------------------------------------- 各部分视图
def _task_summary(task: Any) -> dict[str, Any]:
    result = getattr(task, "result", None) or {}
    return {
        "task_id": getattr(task, "task_id", ""),
        "event_type": getattr(task, "event_type", ""),
        "task_type": getattr(task, "task_type", ""),
        "status": getattr(task, "status", ""),
        "seam_id": getattr(task, "seam_id", None),
        "trace_key": getattr(task, "trace_key", ""),
        "priority": getattr(task, "priority", 0),
        "path": list(getattr(task, "path", []) or []),
        "hops": int(getattr(task, "hops", 0) or 0),
        "outcome": result.get("outcome"),
        "verdict": result.get("verdict"),
        "degraded": bool(getattr(task, "degraded", False)),
        "annotations": list(getattr(task, "annotations", []) or [])[-6:],
        "started_at_ms": _num(getattr(task, "started_at_ms", 0.0)),
        "finished_at_ms": _num(getattr(task, "finished_at_ms", None)),
    }


def _seam_view(task: Any) -> dict[str, Any]:
    result = getattr(task, "result", None) or {}
    weld = result.get("weld_result")
    wr = weld if isinstance(weld, dict) else {}
    features = result.get("features")
    feats = features if isinstance(features, dict) else {}
    attr = result.get("attribution")
    attribution = attr if isinstance(attr, dict) else {}
    penetration = _num(wr.get("penetration_mm"))
    if penetration is None:
        penetration = _num(result.get("penetration_mm"))
    if penetration is None:
        penetration = _num(feats.get("keyhole_mean_mm"))
    if penetration is None:
        penetration = _num(feats.get("penetration_mm"))
    verdict = result.get("verdict") or wr.get("verdict")
    return {
        "task_id": getattr(task, "task_id", ""),
        "seam_id": getattr(task, "seam_id", None) or result.get("seam_id") or wr.get("seam_id"),
        "trace_key": getattr(task, "trace_key", ""),
        "verdict": verdict,
        "outcome": result.get("outcome"),
        "reason": result.get("reason") or wr.get("reason"),
        "sa04_outcome": result.get("sa04_outcome"),
        "penetration_mm": _round(penetration, 4),
        "confidence": _round(wr.get("confidence"), 4),
        "bias_mm": _round(wr.get("bias_mm"), 4),
        "model_version": wr.get("model_version") or result.get("model_version"),
        "threshold_version": wr.get("threshold_version"),
        "attribution_category": attribution.get("category"),
        "degraded": bool(getattr(task, "degraded", False)),
        "annotations": list(getattr(task, "annotations", []) or [])[-4:],
        "path": list(getattr(task, "path", []) or []),
        "hops": int(getattr(task, "hops", 0) or 0),
        "applied": (
            _compact(result.get("applied"), max_str=80, max_items=6, depth=2)
            if result.get("applied") is not None else None
        ),
        "at_ms": _num(getattr(task, "finished_at_ms", None) or getattr(task, "started_at_ms", 0.0)),
    }


def _agent_cards(system: Any, tasks: list[Any], guardian: Any) -> list[dict[str, Any]]:
    heartbeats = dict(getattr(guardian, "heartbeats", {}) or {}) if guardian else {}
    disabled = set(getattr(system.orchestrator, "disabled_agents", set()) or set())
    last_by_agent: dict[str, Any] = {}
    for task in reversed(tasks):
        for aid in getattr(task, "path", []) or []:
            if aid not in last_by_agent:
                last_by_agent[aid] = task
    out: list[dict[str, Any]] = []
    for aid in AGENT_IDS:
        agent = system.agents.get(aid)
        enabled = aid not in disabled
        offline_only = aid in OFFLINE_ONLY_AGENTS
        last = last_by_agent.get(aid)
        out.append({
            "id": aid,
            "name": getattr(agent, "name", aid) if agent else aid,
            "question": getattr(agent, "question", "") if agent else "",
            "version": getattr(agent, "version", "") if agent else "",
            "nominal_latency_ms": _num(getattr(agent, "nominal_latency_ms", 0.0)),
            "gpu_pct": _num(getattr(agent, "gpu_pct", 0.0)),
            "uses_llm": bool(getattr(agent, "uses_llm", False)) if agent else False,
            "enabled": enabled,
            "offline_only": offline_only,
            "heartbeats": int(heartbeats.get(aid, 0) or 0),
            "status": (
                "disabled" if not enabled else ("offline_only" if offline_only else "online")
            ),
            "last_task_id": getattr(last, "task_id", None) if last else None,
            "last_status": getattr(last, "status", None) if last else None,
            "last_outcome": (getattr(last, "result", None) or {}).get("outcome") if last else None,
            "last_at_ms": _num(getattr(last, "finished_at_ms", None)) if last else None,
        })
    return out


def _suggestions(system: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for msg in reversed(list(getattr(system, "messages", []) or [])):
        if getattr(msg, "contract", None) != "param.suggest":
            continue
        payload = getattr(msg, "payload", None)
        if not isinstance(payload, dict):
            continue
        key = (
            payload.get("seam_id") or getattr(msg, "seam_id", None),
            payload.get("change_seq"),
        )
        dedup = key if key != (None, None) else getattr(msg, "idempotency_key", id(msg))
        if dedup in seen:
            continue
        seen.add(dedup)
        out.append({
            "message_id": getattr(msg, "message_id", ""),
            "task_id": getattr(msg, "task_id", ""),
            "trace_key": getattr(msg, "trace_key", ""),
            "seam_id": payload.get("seam_id") or getattr(msg, "seam_id", None),
            "changes": _clean(payload.get("changes")),
            "params": _clean(payload.get("params")),
            "basis": payload.get("basis"),
            "worst_consequence": payload.get("worst_consequence"),
            "suggested_level": payload.get("suggested_level"),
            "reason": payload.get("reason"),
            "change_seq": payload.get("change_seq"),
            "contract": getattr(msg, "contract", ""),
            "version": getattr(msg, "version", ""),
            "producer": getattr(msg, "producer", ""),
            "at_ms": _num(getattr(msg, "created_at_ms", None)),
        })
        if len(out) >= 8:
            break
    return out


def _token_views(system: Any, now_ms: float) -> dict[str, list[dict[str, Any]]]:
    approvals = getattr(system, "approvals", None)
    tokens = list(approvals.all_tokens()) if approvals is not None else []
    param: list[dict[str, Any]] = []
    evolution: list[dict[str, Any]] = []
    for tok in tokens:
        expires = _num(getattr(tok, "expires_at_ms", 0.0)) or 0.0
        issued = _num(getattr(tok, "issued_at_ms", 0.0)) or 0.0
        remaining = max(0.0, expires - now_ms)
        subject = getattr(tok, "subject", "param") or "param"
        view = {
            "token_id": getattr(tok, "token_id", ""),
            "kind": "param" if subject == "param" else "evolution",
            "subject": subject,
            "level": getattr(tok, "level", ""),
            "slot_id": getattr(tok, "slot_id", ""),
            "candidate_id": getattr(tok, "candidate_id", ""),
            "scope_dims": sorted(
                str(d) for d in (getattr(tok, "scope_dims", None) or [])
            ),
            "max_delta": _compact(
                getattr(tok, "max_delta", None), max_str=80, max_items=8, depth=2,
            ),
            "signers": sorted(str(s) for s in (getattr(tok, "signers", None) or [])),
            "issued_at_ms": issued,
            "expires_at_ms": expires,
            "remaining_ms": remaining,
            "active": now_ms < expires,
            "expired": now_ms >= expires,
            "seam_id": getattr(tok, "seam_id", None),
            "note": getattr(tok, "note", ""),
        }
        (param if subject == "param" else evolution).append(view)
    param.sort(key=lambda t: t["issued_at_ms"], reverse=True)
    evolution.sort(key=lambda t: t["issued_at_ms"], reverse=True)
    return {"param": param, "evolution": evolution}


def _candidate_view(cand: dict[str, Any]) -> dict[str, Any]:
    report = cand.get("eval_report")
    rep = report if isinstance(report, dict) else {}
    return {
        "candidate_id": cand.get("candidate_id", ""),
        "slot_id": cand.get("slot_id", ""),
        "risk_class": cand.get("risk_class", ""),
        "base_version": cand.get("base_version", ""),
        "candidate_version": cand.get("candidate_version", ""),
        "proposed_content": _compact(
            cand.get("proposed_content"), max_str=240, max_items=8, depth=2,
        ),
        "rationale": _compact(cand.get("rationale", ""), max_str=200, max_items=4, depth=1),
        "evidence": _compact(cand.get("evidence") or [], max_str=120, max_items=6, depth=2),
        "status": cand.get("status", ""),
        "guard": _compact(cand.get("guard") or {}, max_str=160, max_items=8, depth=3),
        "eval": {
            "passed": rep.get("passed"),
            "hard_failures": _compact(
                rep.get("hard_failures") or [], max_str=120, max_items=8, depth=2,
            ),
            "regressions": _compact(
                rep.get("regressions") or [], max_str=140, max_items=6, depth=2,
            ),
            "annotation": _compact(rep.get("annotation", ""), max_str=240, max_items=2, depth=1),
            "delta": _compact(rep.get("delta") or {}, max_str=120, max_items=8, depth=2),
            "active_metrics": _compact(
                rep.get("active_metrics") or {}, max_str=100, max_items=10, depth=2,
            ),
            "candidate_metrics": _compact(
                rep.get("candidate_metrics") or {}, max_str=100, max_items=10, depth=2,
            ),
            "budget": _compact(rep.get("budget") or {}, max_str=80, max_items=8, depth=2),
        },
        "promotion": _compact(cand.get("promotion") or {}, max_str=120, max_items=8, depth=2),
        "created_at_ms": _num(cand.get("created_at_ms")),
        "evaluated_at_ms": _num(cand.get("evaluated_at_ms")),
        "run_count": int(cand.get("run_count", 0) or 0),
    }


def _evolution_view(system: Any) -> dict[str, Any]:
    engine = getattr(system, "evolution_engine", None)
    if engine is None:
        st = system.evolution_status()
        return {
            **st,
            "slots": [],
            "candidates": [],
            "events": [],
            "feedback_recent": [],
            "active_versions": {},
        }
    st = system.evolution_status()
    try:
        analyses = engine.analyze()
    except Exception:  # noqa: BLE001 - 展示层容错
        analyses = {}
    active = st.get("active") or {}
    slots: list[dict[str, Any]] = []
    for spec in st.get("slots", []) or []:
        sid = spec.get("slot_id", "")
        info = analyses.get(sid, {}) if isinstance(analyses, dict) else {}
        active_info = active.get(sid, {}) if isinstance(active, dict) else {}
        merged = dict(spec)
        merged.update({
            "active_version": info.get("active_version") or active_info.get("version_id", ""),
            "active_content": _compact(
                info.get("active_content", active_info.get("content")),
                max_str=220, max_items=6, depth=2,
            ),
            "related_feedback": int(
                info.get("related_feedback", 0) or 0
            ),
            "threshold": info.get("threshold"),
            "ready": bool(info.get("ready", False)),
            "feedback_stats": info.get("feedback_stats") or {},
            "description": info.get("description") or spec.get("description", ""),
        })
        slots.append(merged)
    history = system.evolution_history()
    raw_cands = history.get("candidates") or []
    if isinstance(raw_cands, dict):
        raw_cands = list(raw_cands.values())
    order = history.get("candidate_order") or []
    if order:
        by_id = {
            (c.get("candidate_id") if isinstance(c, dict) else None): c
            for c in raw_cands
        }
        ordered = [by_id[cid] for cid in order if cid in by_id]
        remaining = [
            c for c in raw_cands
            if isinstance(c, dict) and c.get("candidate_id") not in set(order)
        ]
        raw_cands = ordered + remaining
    candidates = [_candidate_view(c) for c in raw_cands if isinstance(c, dict)]
    candidates = list(reversed(candidates[-MAX_CANDIDATES:]))
    events = [
        _compact(e, max_str=140, max_items=6, depth=3)
        for e in reversed((history.get("events") or [])[-MAX_EVENTS:])
    ]
    feedback = [
        _compact(f, max_str=120, max_items=6, depth=3)
        for f in reversed((history.get("feedback") or [])[-8:])
    ]
    return {
        **st,
        "slots": _clean(slots),
        "candidates": _clean(candidates),
        "events": _clean(events),
        "feedback_recent": _clean(feedback),
        "active_versions": _clean(active),
    }


def _redlines_view(system: Any, seams: list[dict[str, Any]],
                   guardian: Any, params: dict[str, float],
                   baseline: dict[str, float]) -> dict[str, Any]:
    frozen = bool(guardian.is_frozen()) if guardian else False
    reason = str(getattr(guardian, "freeze_reason", "") or "") if guardian else ""
    biases = [s["bias_mm"] for s in seams if s.get("bias_mm") is not None]
    last_bias = biases[-1] if biases else None
    max_abs_bias = max((abs(b) for b in biases), default=None)
    r2_exceeded = (last_bias is not None and abs(last_bias) > BIAS_LIMIT_MM)
    try:
        offsets = cumulative_offsets(params, baseline)
    except Exception:  # noqa: BLE001
        offsets = {}
    pct_offsets = {
        k: _round(v, 4) for k, v in offsets.items()
        if k in PCT_DIMS and _num(v) is not None
    }
    max_abs_offset = max((abs(v) for v in pct_offsets.values()), default=0.0)
    r3_exceeded = max_abs_offset >= CUMULATIVE_OFFSET_LIMIT_PCT
    return {
        "r1": {
            "enforced": True,
            "offline_only_agents": sorted(OFFLINE_ONLY_AGENTS),
            "evolution_enabled": getattr(system, "evolution_engine", None) is not None,
            "note": "离线/影子进化；在线子体只读现役版本，产线写白名单仅 SA-04",
        },
        "r2": {
            "limit_mm": BIAS_LIMIT_MM,
            "last_bias_mm": last_bias,
            "max_abs_bias_mm": max_abs_bias,
            "exceeded": bool(r2_exceeded or (frozen and "R-2" in reason)),
        },
        "r3": {
            "limit_pct": CUMULATIVE_OFFSET_LIMIT_PCT,
            "offsets_pct": pct_offsets,
            "max_abs_offset_pct": _round(max_abs_offset, 4),
            "exceeded": bool(r3_exceeded or (frozen and "R-3" in reason)),
        },
    }


def _drift_view(task: Any) -> dict[str, Any]:
    result = getattr(task, "result", None) or {}
    return {
        "task_id": getattr(task, "task_id", ""),
        "trace_key": getattr(task, "trace_key", ""),
        "outcome": result.get("outcome"),
        "status": getattr(task, "status", ""),
        "alert": _clean(result.get("alert") or {}),
        "analysis": _compact(result.get("analysis") or {}, max_str=120, max_items=8, depth=2),
        "recommendation": result.get("recommendation"),
        "rolled_back_to": result.get("rolled_back_to"),
        "at_ms": _num(getattr(task, "finished_at_ms", None) or getattr(task, "started_at_ms", 0.0)),
    }


def _calibration_view(task: Any) -> dict[str, Any]:
    result = getattr(task, "result", None) or {}
    return {
        "task_id": getattr(task, "task_id", ""),
        "trace_key": getattr(task, "trace_key", ""),
        "outcome": result.get("outcome"),
        "status": getattr(task, "status", ""),
        "candidate_version": result.get("candidate_version"),
        "version_decision": _compact(
            result.get("version_decision") or {}, max_str=160, max_items=10, depth=2,
        ),
        "calibration": _compact(
            result.get("calibration") or {}, max_str=160, max_items=10, depth=2,
        ),
        "shadow": _compact(result.get("shadow") or {}, max_str=100, max_items=8, depth=2),
        "degraded": bool(getattr(task, "degraded", False)),
        "at_ms": _num(getattr(task, "finished_at_ms", None) or getattr(task, "started_at_ms", 0.0)),
    }


def _gate_records(guardian: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    decisions: list[dict[str, Any]] = []
    if guardian is not None:
        for rec in reversed((getattr(guardian, "decision_log", []) or [])[-12:]):
            d = rec.get("decision") if isinstance(rec.get("decision"), dict) else {}
            outcomes = []
            for o in d.get("outcomes", []) or []:
                if isinstance(o, dict):
                    outcomes.append({
                        "gate": o.get("gate"),
                        "passed": o.get("passed"),
                        "decision": o.get("decision"),
                        "reason": o.get("reason"),
                        "evidence": _compact(o.get("evidence") or {}, max_str=110, max_items=6, depth=3),
                    })
            decisions.append({
                "seam_id": rec.get("seam_id"),
                "trace_key": rec.get("trace_key"),
                "level": rec.get("level"),
                "at_ms": _num(rec.get("at_ms")),
                "allowed": d.get("allowed"),
                "decision": d.get("decision"),
                "reason": d.get("reason"),
                "freeze_requested": d.get("freeze_requested"),
                "effective_candidate": _compact(
                    d.get("effective_candidate"), max_str=100, max_items=8, depth=2,
                ),
                "outcomes": outcomes,
            })
    vetoes: list[dict[str, Any]] = []
    if guardian is not None:
        for v in reversed((getattr(guardian, "veto_log", []) or [])[-8:]):
            vetoes.append(_compact(v, max_str=140, max_items=8, depth=3))
    return _clean(decisions), _clean(vetoes)


def _messages_view(system: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for msg in reversed((getattr(system, "messages", []) or [])[-MAX_MESSAGES:]):
        payload = getattr(msg, "payload", None)
        out.append({
            "message_id": getattr(msg, "message_id", ""),
            "contract": getattr(msg, "contract", ""),
            "version": getattr(msg, "version", ""),
            "producer": getattr(msg, "producer", ""),
            "trace_key": getattr(msg, "trace_key", ""),
            "task_id": getattr(msg, "task_id", ""),
            "seam_id": getattr(msg, "seam_id", None),
            "idempotency_key": getattr(msg, "idempotency_key", ""),
            "created_at_ms": _num(getattr(msg, "created_at_ms", None)),
            "payload": _compact(
                payload if isinstance(payload, dict) else _clean(payload),
                max_str=150, max_items=8, depth=3,
            ),
        })
    return _clean(out)


def _audit_view(system: Any) -> list[dict[str, Any]]:
    audit = getattr(system, "audit", None)
    records = list(audit.records()) if audit is not None else []
    out: list[dict[str, Any]] = []
    for rec in reversed(records[-MAX_AUDIT:]):
        d = rec.to_dict() if hasattr(rec, "to_dict") else rec
        if not isinstance(d, dict):
            continue
        out.append({
            "seq": d.get("seq"),
            "actor": d.get("actor", ""),
            "action": d.get("action", ""),
            "trace_key": d.get("trace_key", ""),
            "evidence_id": d.get("evidence_id", ""),
            "contract_version": d.get("contract_version", ""),
            "executed_at_ms": _num(d.get("executed_at_ms")),
            "recorded_at_ms": _num(d.get("recorded_at_ms")),
            "record_hash": str(d.get("record_hash", ""))[:16],
            "prev_hash": str(d.get("prev_hash", ""))[:16],
            "detail": _compact(d.get("detail") or {}, max_str=220, max_items=10, depth=3),
        })
    return _clean(out)


def _process_card_view(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "card_no": card.get("card_no", ""),
        "version": card.get("version", ""),
        "material": card.get("material", ""),
        "thickness_mm": _num(card.get("thickness_mm")),
        "joint_type": card.get("joint_type", ""),
        "penetration_window_mm": _clean(card.get("penetration_window_mm") or []),
        "baseline_params": _clean(card.get("baseline_params") or {}),
        "param_windows": _clean(card.get("param_windows") or {}),
    }


# ---------------------------------------------------------------------- 主入口
def build_state(system: Any, *, revision: int = 0,
                session_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """构建 HMI 状态快照（纯函数式只读；返回已清洗的 JSON 安全字典）。"""
    clock: Clock = system.clock
    now_ms = float(clock.now_ms())
    guardian = getattr(system, "guardian", None)
    tasks = list(system.tasks())
    world = system.world
    level = getattr(world, "level", "L2")

    # 工艺卡与窗口
    all_cards: list[dict[str, Any]] = []
    try:
        all_cards = [_process_card_view(c) for c in system.cards.all_active()]
    except Exception:  # noqa: BLE001
        all_cards = []
    primary_card: dict[str, Any] = {}
    try:
        primary_card = _process_card_view(
            system.cards.get_active("aluminum", 1.5, "butt")
        )
    except Exception:  # noqa: BLE001
        primary_card = all_cards[0] if all_cards else {}
    window = primary_card.get("penetration_window_mm") or [1.0, 1.8]
    if not isinstance(window, list) or len(window) != 2:
        window = [1.0, 1.8]

    # 产线参数与红线
    plant = system.plant
    params = {k: float(v) for k, v in plant.read_params().items()}
    baseline = {k: float(v) for k, v in plant.baseline.items()}
    write_log = [
        _compact(entry, max_str=80, max_items=8, depth=2)
        for entry in reversed((getattr(plant, "write_log", []) or [])[-8:])
    ]

    # 焊缝与任务
    seam_tasks = [t for t in tasks if getattr(t, "event_type", "") == "weld.result"]
    seams = [_seam_view(t) for t in seam_tasks[-MAX_SEAMS:]]
    task_summaries = [_task_summary(t) for t in reversed(tasks[-MAX_TASKS:])]
    pending_human: list[dict[str, Any]] = []
    for task in reversed(tasks):
        if getattr(task, "status", "") != "PENDING_HUMAN":
            continue
        result = getattr(task, "result", None) or {}
        pending_human.append({
            "task_id": getattr(task, "task_id", ""),
            "seam_id": getattr(task, "seam_id", None) or result.get("seam_id"),
            "trace_key": getattr(task, "trace_key", ""),
            "status": getattr(task, "status", ""),
            "outcome": result.get("outcome"),
            "attribution_category": result.get("attribution_category"),
            "eight_d_markdown": result.get("eight_d_markdown") or "",
            "annotations": list(getattr(task, "annotations", []) or [])[-4:],
            "path": list(getattr(task, "path", []) or []),
            "arrived_at_ms": _num(
                getattr(task, "finished_at_ms", None) or getattr(task, "started_at_ms", 0.0)
            ),
        })
        if len(pending_human) >= 10:
            break

    # 问答/漂移/标定
    answers: list[dict[str, Any]] = []
    for task in reversed(tasks):
        if getattr(task, "event_type", "") != "knowledge.query":
            continue
        result = getattr(task, "result", None) or {}
        answers.append({
            "task_id": getattr(task, "task_id", ""),
            "trace_key": getattr(task, "trace_key", ""),
            "query": result.get("query"),
            "requester": result.get("requester"),
            "answer": result.get("answer"),
            "certain": bool(result.get("certain")),
            "citations": _clean(result.get("citations") or []),
            "outcome": result.get("outcome"),
            "status": getattr(task, "status", ""),
            "at_ms": _num(getattr(task, "finished_at_ms", None) or getattr(task, "started_at_ms", 0.0)),
        })
        if len(answers) >= 6:
            break
    drift = [
        _drift_view(t) for t in reversed(tasks)
        if getattr(t, "event_type", "") == "drift.alert"
    ][:6]
    calibration = [
        _calibration_view(t) for t in reversed(tasks)
        if getattr(t, "event_type", "") == "calibration.done"
    ][:6]

    # 守门与红线
    gate_decisions, vetoes = _gate_records(guardian)
    watchdog: dict[str, Any] = {}
    if guardian is not None:
        try:
            watchdog = _clean(guardian.watchdog_state())
        except Exception:  # noqa: BLE001
            watchdog = {}
    if not isinstance(watchdog, dict):
        watchdog = {}
    freeze_log = [
        _compact(item, max_str=140, max_items=8, depth=3)
        for item in reversed((getattr(guardian, "freeze_log", []) or [])[-8:])
    ] if guardian is not None else []
    redlines = _redlines_view(system, seams, guardian, params, baseline)

    # 模型仓库
    try:
        model_versions = list(system.models.all_versions())
    except Exception:  # noqa: BLE001
        model_versions = []

    # 审计/消息/建议/令牌/进化
    audit = _audit_view(system)
    audit_records = int(system.audit.count())
    try:
        audit_integrity = bool(system.audit.verify_integrity())
    except Exception:  # noqa: BLE001
        audit_integrity = False
    messages = _messages_view(system)
    suggestions = _suggestions(system)
    tokens = _token_views(system, now_ms)
    evolution = _evolution_view(system)
    agents = _agent_cards(system, tasks, guardian)

    meta = dict(DEFAULT_SESSION_META)
    if session_meta:
        meta.update(session_meta)
    meta["auto_confirm"] = bool(getattr(system.orchestrator, "auto_confirm", meta.get("auto_confirm", True)))
    if guardian is not None:
        meta["closed"] = bool(meta.get("closed", False))

    state: dict[str, Any] = {
        "revision": int(revision),
        "clock_ms": now_ms,
        "clock_iso": clock.iso(now_ms),
        "level": level,
        "level_semantics": LEVEL_SEMANTICS.get(level, ""),
        "levels": list(LEVEL_SEMANTICS.keys()),
        "frozen": bool(guardian.is_frozen()) if guardian else False,
        "freeze_reason": str(getattr(guardian, "freeze_reason", "") or "") if guardian else "",
        "freeze_evidence": _compact(
            getattr(guardian, "freeze_evidence", {}) if guardian else {},
            max_str=160, max_items=8, depth=3,
        ),
        "freeze_log": _clean(freeze_log),
        "process_window_mm": [float(window[0]), float(window[1])],
        "card": _clean(primary_card),
        "cards": _clean(all_cards),
        "plant": {
            "params": _clean(params),
            "baseline": _clean(baseline),
            "write_log": _clean(write_log),
            "last_write": _clean(write_log[0]) if write_log else None,
            "serving": bool(getattr(plant, "serving", True)),
        },
        "redlines": redlines,
        "watchdog": watchdog,
        "model_active": system.models.active_version(),
        "model_versions": model_versions,
        "audit_integrity": audit_integrity,
        "audit_records": audit_records,
        "archive_seams": int(system.archive.count_seams()),
        "experiment_samples": int(system.experiments.sample_count()),
        "task_status": system.orchestrator.status_counts(),
        "tasks_total": len(tasks),
        "agents": agents,
        "tasks": _clean(task_summaries),
        "seams": _clean(seams),
        "pending_human": _clean(pending_human),
        "suggestions": _clean(suggestions),
        "answers": _clean(answers),
        "drift": _clean(drift),
        "calibration": _clean(calibration),
        "tokens": _clean(tokens),
        "gate_decisions": gate_decisions,
        "vetoes": vetoes,
        "evolution": _clean(evolution),
        "audit": audit,
        "messages": messages,
        "session": _clean(meta),
    }
    return _clean(state)
