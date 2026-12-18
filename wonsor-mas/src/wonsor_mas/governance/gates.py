"""七道门控 G1–G7（表 7-2）的确定性判定与证据生成。

执行归属：
- G1 硬边界、G2 单次限幅、G3 速率限制、G5 工艺规则、G6 双签、G7 看门狗 由 SA-07 执行；
- G4 仿真预演由 SA-04 调用仿真工具，SA-07 校验（超时按 I-13 跳过 G4 并记录）。
任一道拒绝即整体拒绝；G2 超限按限幅截断后重新评估；G6 缺失转人工队列不执行。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .auth import AuthToken, validate_token
from .redlines import (
    BIAS_LIMIT_MM,
    CUMULATIVE_OFFSET_LIMIT_PCT,
    PCT_DIMS,
    bias_exceeded,
    cumulative_exceeded,
)

# 设备能力与工艺窗口的硬边界默认值（与工艺卡 param_windows 取交集）
HARD_LIMITS: dict[str, tuple[float, float]] = {
    "power_kw": (0.5, 10.0),
    "speed_m_per_min": (0.5, 10.0),
    "defocus_mm": (-3.0, 3.0),
    "wobble_amp_mm": (0.0, 2.0),
    "wobble_freq_hz": (0.0, 300.0),
    "gas_flow_lpm": (10.0, 25.0),
}

# 表 7-2 G2：单次变更限幅（相对当前值；离焦为绝对 mm）
G2_SINGLE_LIMITS: dict[str, float] = {
    "power_kw": 0.05,
    "speed_m_per_min": 0.03,
    "defocus_mm": 0.3,
}
G2_ABS_DIMS = frozenset({"defocus_mm"})

G3_INTERVAL_SEAMS = 20
G3_CUMULATIVE_PCT_LIMIT = 10.0

FORMING_LIMITS: dict[str, float] = {
    "porosity_risk": 0.6,
    "undercut_risk": 0.5,
    "spatter_risk": 0.7,
}

_EPS = 1e-9


@dataclass
class GateOutcome:
    gate: str
    passed: bool
    decision: str  # PASS / REJECT / TRUNCATE / QUEUE / SKIP_TIMEOUT
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "gate": self.gate,
            "passed": self.passed,
            "decision": self.decision,
            "reason": self.reason,
            "evidence": self.evidence,
        }


@dataclass
class WatchdogState:
    frozen: bool = False
    reason: str = ""
    missed_seams: int = 0
    confidence_declining: bool = False
    heartbeats: dict[str, int] = field(default_factory=dict)


@dataclass
class GateContext:
    seam_id: str
    trace_key: str
    level: str
    material: str
    thickness_mm: float
    joint_type: str
    equipment_state: str
    baseline: dict[str, float]
    current: dict[str, float]
    candidate: dict[str, float]
    process_card: dict[str, Any]
    param_windows: dict[str, tuple[float, float]]
    coverage: Any = None  # ParameterCoverage-like: .covers(params), .to_dict()
    seam_index: int = 0
    change_history: list[dict[str, Any]] = field(default_factory=list)
    cumulative_offsets: dict[str, float] = field(default_factory=dict)
    sim_runner: Callable[[dict[str, float]], dict[str, Any]] | None = None
    auth_token: AuthToken | None = None
    watchdog: WatchdogState | None = None
    now_ms: float = 0.0
    model_version: str = ""
    contract_version: str = ""
    card_version: str = ""

    def card_version_str(self) -> str:
        return self.card_version or str(self.process_card.get("version", ""))


@dataclass
class GateDecision:
    allowed: bool
    decision: str  # APPLY / REJECT / QUEUE / NO_CHANGE
    reason: str
    effective_candidate: dict[str, float]
    outcomes: list[GateOutcome] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    freeze_requested: bool = False

    def outcome(self, gate: str) -> GateOutcome | None:
        for o in self.outcomes:
            if o.gate == gate:
                return o
        return None

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "decision": self.decision,
            "reason": self.reason,
            "effective_candidate": dict(self.effective_candidate),
            "freeze_requested": self.freeze_requested,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "evidence": self.evidence,
        }


def _changed_dims(effective: dict[str, float], current: dict[str, float]) -> list[str]:
    return [d for d in effective if abs(effective[d] - current.get(d, 0.0)) > _EPS]


def gate_g1(ctx: GateContext, effective: dict[str, float]) -> GateOutcome:
    evidence: dict[str, Any] = {
        "candidate": dict(effective),
        "boundary_definition_version": ctx.card_version_str(),
        "windows": {k: list(v) for k, v in ctx.param_windows.items()},
    }
    violations = []
    for dim, value in effective.items():
        window = ctx.param_windows.get(dim) or HARD_LIMITS.get(dim)
        if window is None:
            violations.append({"param": dim, "value": value, "reason": "no_defined_boundary"})
            continue
        lo, hi = window
        if value < lo - _EPS or value > hi + _EPS:
            violations.append(
                {"param": dim, "value": value, "allowed": [lo, hi], "reason": "out_of_hard_boundary"}
            )
    coverage_ok = False
    coverage_info: dict[str, Any] = {"available": False}
    if ctx.coverage is not None:
        coverage_ok = ctx.coverage.covers(effective)
        coverage_info = ctx.coverage.to_dict()
        coverage_info["available"] = True
        coverage_info["covered"] = coverage_ok
    evidence["coverage"] = coverage_info
    if violations:
        evidence["violations"] = violations
        return GateOutcome("G1", False, "REJECT", "out_of_hard_boundary", evidence)
    if not coverage_ok:
        evidence["violations"] = [
            {"reason": "out_of_sample_coverage", "candidate": dict(effective)}
        ]
        return GateOutcome("G1", False, "REJECT", "out_of_sample_coverage", evidence)
    return GateOutcome("G1", True, "PASS", "within_boundary_and_coverage", evidence)


def gate_g2(ctx: GateContext, effective: dict[str, float]) -> GateOutcome:
    deltas: dict[str, float] = {}
    truncations: dict[str, dict[str, float]] = {}
    for dim, limit in G2_SINGLE_LIMITS.items():
        if dim not in effective or dim not in ctx.current:
            continue
        cur = float(ctx.current[dim])
        cand = float(effective[dim])
        delta = cand - cur
        deltas[dim] = delta
        max_abs = limit if dim in G2_ABS_DIMS else abs(cur) * limit
        if abs(delta) > max_abs + 1e-12:
            sign = 1.0 if delta > 0 else -1.0
            new_val = cur + sign * max_abs
            truncations[dim] = {"from": cand, "to": new_val, "delta": delta, "max_delta": max_abs}
            effective[dim] = new_val
    evidence = {
        "deltas": deltas,
        "limits": dict(G2_SINGLE_LIMITS),
        "truncated": bool(truncations),
        "truncations": truncations,
    }
    if truncations:
        return GateOutcome("G2", True, "TRUNCATE", "single_step_truncated", evidence)
    return GateOutcome("G2", True, "PASS", "within_single_step_limit", evidence)


def gate_g3(ctx: GateContext, effective: dict[str, float]) -> GateOutcome:
    changed = _changed_dims(effective, ctx.current)
    evidence: dict[str, Any] = {
        "seam_index": ctx.seam_index,
        "interval_required": G3_INTERVAL_SEAMS,
        "changed_dims": changed,
        "cumulative_offsets": {},
        "cooldowns": {},
    }
    cooldown_blocked: list[str] = []
    for dim in changed:
        last = None
        for h in ctx.change_history:
            if h.get("dim") == dim:
                li = h.get("seam_index")
                if li is not None and (last is None or li > last):
                    last = li
        if last is not None:
            gap = ctx.seam_index - last
            evidence["cooldowns"][dim] = {"last_change_seam_index": last, "gap": gap}
            if gap < G3_INTERVAL_SEAMS:
                cooldown_blocked.append(f"{dim}:{gap}/{G3_INTERVAL_SEAMS}")
    # 累计偏移（相对基线）：百分比维度用 %；离焦用 mm 直接受 G1 硬边界约束
    freeze_requested = False
    reason = ""
    for dim in changed:
        base = ctx.baseline.get(dim)
        if base is None:
            continue
        if dim in PCT_DIMS and abs(base) > _EPS:
            new_pct = (effective[dim] - base) / abs(base) * 100.0
            evidence["cumulative_offsets"][dim] = {
                "prospective_pct": round(new_pct, 4),
                "limit_pct": CUMULATIVE_OFFSET_LIMIT_PCT,
                "g3_limit_pct": G3_CUMULATIVE_PCT_LIMIT,
            }
            if cumulative_exceeded(new_pct):
                freeze_requested = True
                reason = (
                    f"cumulative_offset_limit_8pct:{dim}:{new_pct:.2f}% "
                    f"manual_reset_required"
                )
                evidence["manual_reset_required"] = True
                evidence["redline"] = "R-3"
                break
    if freeze_requested:
        return GateOutcome("G3", False, "REJECT", reason, evidence)
    if cooldown_blocked:
        evidence["queue_until"] = {
            "seam_index": ctx.seam_index + G3_INTERVAL_SEAMS
        }
        return GateOutcome("G3", False, "QUEUE", "rate_limit_cooldown:" + ",".join(cooldown_blocked), evidence)
    return GateOutcome("G3", True, "PASS", "rate_limit_ok", evidence)


def gate_g4(ctx: GateContext, effective: dict[str, float]) -> tuple[GateOutcome, dict[str, Any] | None]:
    evidence: dict[str, Any] = {
        "inputs": dict(effective),
        "model_version": ctx.model_version,
        "timeout_degraded": False,
    }
    if ctx.sim_runner is None:
        return GateOutcome("G4", False, "REJECT", "simulation_not_provided", evidence), None
    try:
        sim = ctx.sim_runner(effective)
    except Exception as exc:  # 超时或服务异常
        name = type(exc).__name__
        if "Timeout" in name:
            evidence["timeout_degraded"] = True
            evidence["error"] = str(exc)
            return GateOutcome("G4", True, "SKIP_TIMEOUT", "simulation_timeout_skipped", evidence), None
        evidence["error"] = f"{name}: {exc}"
        return GateOutcome("G4", False, "REJECT", "simulation_failed", evidence), None
    evidence["outputs"] = sim
    evidence["model_version"] = sim.get("model_version", ctx.model_version)
    if sim.get("timeout"):
        evidence["timeout_degraded"] = True
        return GateOutcome("G4", True, "SKIP_TIMEOUT", "simulation_timeout_skipped", evidence), sim
    if not sim.get("ok", False):
        return GateOutcome("G4", False, "REJECT", "simulation_failed", evidence), sim
    window = ctx.process_card.get("penetration_window_mm") or [0.0, float("inf")]
    pred = sim.get("predicted_penetration_mm")
    forming = sim.get("forming", {}) or {}
    violations = []
    if pred is None or pred < window[0] - _EPS or pred > window[1] + _EPS:
        violations.append({"metric": "predicted_penetration_mm", "value": pred, "window": window})
    for metric, limit in FORMING_LIMITS.items():
        if metric in forming and forming[metric] > limit + _EPS:
            violations.append({"metric": metric, "value": forming[metric], "limit": limit})
    if violations:
        evidence["violations"] = violations
        evidence["counterexample"] = True
        return GateOutcome("G4", False, "REJECT", "simulation_out_of_bounds", evidence), sim
    return GateOutcome("G4", True, "PASS", "simulation_preview_ok", evidence), sim


def gate_g5(ctx: GateContext, effective: dict[str, float]) -> GateOutcome:
    rules = ctx.process_card.get("rules", []) or []
    checked = []
    conflicts = []
    for rule in rules:
        mat = rule.get("material")
        joint = rule.get("joint_type")
        if mat and mat != ctx.material:
            continue
        if joint and joint != ctx.joint_type:
            continue
        param = rule.get("param")
        op = rule.get("op")
        target = rule.get("value")
        if param not in effective:
            continue
        value = float(effective[param])
        checked.append(rule.get("rule_id"))
        ok = True
        if op == ">=":
            ok = value >= float(target) - _EPS
        elif op == "<=":
            ok = value <= float(target) + _EPS
        elif op == "==":
            ok = abs(value - float(target)) <= _EPS
        elif op == "!=":
            ok = abs(value - float(target)) > _EPS
        else:
            raise ValueError(f"未知规则运算符: {op}")
        if not ok:
            conflicts.append({
                "rule_id": rule.get("rule_id"),
                "clause": rule.get("clause"),
                "param": param,
                "op": op,
                "value": target,
                "candidate_value": value,
                "description": rule.get("description", ""),
            })
    evidence = {
        "triggered_clauses": [c["clause"] for c in conflicts],
        "process_card_version": ctx.card_version_str(),
        "conflicts": conflicts,
        "checked_rules": checked,
        "candidate": dict(effective),
    }
    if conflicts:
        return GateOutcome("G5", False, "REJECT", "process_rule_conflict", evidence)
    return GateOutcome("G5", True, "PASS", "process_rules_ok", evidence)


def gate_g6(ctx: GateContext, effective: dict[str, float]) -> GateOutcome:
    changes = {
        dim: abs(float(effective[dim]) - float(ctx.current.get(dim, 0.0)))
        for dim in _changed_dims(effective, ctx.current)
    }
    evidence: dict[str, Any] = {
        "level": ctx.level,
        "changes": changes,
        "auth_token": None,
    }
    if ctx.auth_token is None:
        return GateOutcome("G6", False, "QUEUE", "auth_required:manual_confirm_queue", evidence)
    token = ctx.auth_token
    evidence["auth_token"] = token.to_dict()
    ok, reason = validate_token(token, level=ctx.level, changes=changes, now_ms=ctx.now_ms)
    if not ok:
        return GateOutcome("G6", False, "QUEUE", f"auth_invalid:{reason}", evidence)
    return GateOutcome("G6", True, "PASS", "dual_sign_ok", evidence)


def gate_g7(ctx: GateContext, effective: dict[str, float]) -> GateOutcome:
    del effective
    wd = ctx.watchdog
    evidence: dict[str, Any] = {
        "watchdog": None if wd is None else {
            "frozen": wd.frozen,
            "reason": wd.reason,
            "missed_seams": wd.missed_seams,
            "confidence_declining": wd.confidence_declining,
            "heartbeats": dict(wd.heartbeats),
        }
    }
    if wd is None:
        return GateOutcome("G7", True, "PASS", "watchdog_not_observed", evidence)
    if wd.frozen or wd.missed_seams > 3 or wd.confidence_declining:
        reason = wd.reason or (
            "detection_lost_over_3_seams" if wd.missed_seams > 3 else "confidence_declining"
        )
        return GateOutcome("G7", False, "REJECT", f"watchdog_frozen:{reason}", evidence)
    return GateOutcome("G7", True, "PASS", "watchdog_ok", evidence)


def evaluate_gates(ctx: GateContext) -> GateDecision:
    """顺序执行 G1→G7；任一拒绝（或 QUEUE）即终止并返回整体判定。"""
    outcomes: list[GateOutcome] = []
    effective = {k: float(v) for k, v in ctx.candidate.items()}

    # G1 硬边界（含样本覆盖凸包）
    o = gate_g1(ctx, effective)
    outcomes.append(o)
    if not o.passed:
        return GateDecision(False, "REJECT", o.reason, effective, outcomes,
                            {"gates": [x.to_dict() for x in outcomes]})

    # G2 单次限幅（超限截断后重新评估）
    o = gate_g2(ctx, effective)
    outcomes.append(o)

    # 截断后若无实际变化 → NO_CHANGE（不建议调整）
    changed = _changed_dims(effective, ctx.current)
    if not changed:
        return GateDecision(False, "NO_CHANGE", "no_effective_change_after_truncation",
                            effective, outcomes, {"gates": [x.to_dict() for x in outcomes]})

    # G3 速率限制
    o = gate_g3(ctx, effective)
    outcomes.append(o)
    if not o.passed:
        decision = "QUEUE" if o.decision == "QUEUE" else "REJECT"
        freeze = bool(o.evidence.get("manual_reset_required"))
        return GateDecision(False, decision, o.reason, effective, outcomes,
                            {"gates": [x.to_dict() for x in outcomes], "redline": "R-3" if freeze else None},
                            freeze_requested=freeze)

    # G4 仿真预演（超时跳过并记录）
    o, _sim = gate_g4(ctx, effective)
    outcomes.append(o)
    if not o.passed:
        return GateDecision(False, "REJECT", o.reason, effective, outcomes,
                            {"gates": [x.to_dict() for x in outcomes]})

    # G5 工艺规则
    o = gate_g5(ctx, effective)
    outcomes.append(o)
    if not o.passed:
        return GateDecision(False, "REJECT", o.reason, effective, outcomes,
                            {"gates": [x.to_dict() for x in outcomes]})

    # G6 双签（缺失/无效转人工队列）
    o = gate_g6(ctx, effective)
    outcomes.append(o)
    if not o.passed:
        return GateDecision(False, "QUEUE", o.reason, effective, outcomes,
                            {"gates": [x.to_dict() for x in outcomes]})

    # G7 看门狗
    o = gate_g7(ctx, effective)
    outcomes.append(o)
    if not o.passed:
        return GateDecision(False, "REJECT", o.reason, effective, outcomes,
                            {"gates": [x.to_dict() for x in outcomes]})

    return GateDecision(True, "APPLY", "all_gates_passed", effective, outcomes,
                        {"gates": [x.to_dict() for x in outcomes]})


def check_bias_freeze(bias_mm: float | None) -> str | None:
    if bias_exceeded(bias_mm):
        return (
            f"红线二：|b|={abs(float(bias_mm)):.3f}mm > {BIAS_LIMIT_MM}mm，"
            f"检测偏差未校正，冻结闭环并转 L0 只读（需金相复核）"
        )
    return None
