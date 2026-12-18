"""熔深回归小模型（检测侧）：小模型回归 + 机理层（J/E 一致性校验）。

判定口径（合并评审版 4.3）：
- 三段式：合格 / 疑似 / 不合格；置信不足即疑似；
- 拒判：信号丢失 > 窗口 20% 或置信度低于阈值则整段拒判转人工；
- 回归结果与热输入趋势矛盾时判“不可信”，而非强行输出。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .physics import heat_input_pair


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


@dataclass
class JudgementModel:
    slope: float = 0.99
    intercept: float = 0.02
    confidence_threshold: float = 0.45      # 低于此值 → 拒判
    suspect_confidence: float = 0.75        # 低于此值（但过拒判线）→ 疑似
    bias_mm: float = 0.01                   # 检测偏差估计 b（标定给出）
    ng_margin_ratio: float = 0.05           # 下限外的“明确低于”余量
    j_min_ok: float = 10.0                  # 热输入与“合格”一致的范围
    j_max_ok: float = 250.0
    physics_tolerance_mm: float = 0.5       # 回归熔深与物理先验 0.03*J 的最大允许偏差
    ci_z: float = 1.96
    version: str = "M-1.0.0"

    @classmethod
    def from_bundle(cls, bundle: dict[str, Any]) -> "JudgementModel":
        cfg = bundle.get("judgement", {}) or {}
        return cls(
            slope=float(cfg.get("slope", 0.99)),
            intercept=float(cfg.get("intercept", 0.02)),
            confidence_threshold=float(cfg.get("confidence_threshold", 0.45)),
            suspect_confidence=float(cfg.get("suspect_confidence", 0.75)),
            bias_mm=float(cfg.get("bias_mm", 0.01)),
            ng_margin_ratio=float(cfg.get("ng_margin_ratio", 0.05)),
            j_min_ok=float(cfg.get("j_min_ok", 10.0)),
            j_max_ok=float(cfg.get("j_max_ok", 250.0)),
            physics_tolerance_mm=float(cfg.get("physics_tolerance_mm", 0.5)),
            ci_z=float(cfg.get("ci_z", 1.96)),
            version=str(bundle.get("version", cfg.get("version", "M-1.0.0"))),
        )

    def predict(
        self,
        features: dict[str, Any],
        params: dict[str, Any],
        thickness_mm: float,
        sensor_health: float = 1.0,
    ) -> dict[str, Any]:
        km = float(features["keyhole_mean_mm"])
        ks = float(features.get("keyhole_std_mm", 0.0))
        n = int(features.get("sample_count", 1) or 1)
        penetration = self.slope * km + self.intercept
        cv = ks / max(abs(km), 1e-9)
        quality_conf = _clamp01(1.0 - 2.0 * cv)
        confidence = _clamp01(quality_conf * _clamp01(sensor_health))
        ci_half = max(0.005, self.ci_z * ks / math.sqrt(max(n, 1)))
        phys = heat_input_pair(params, thickness_mm)
        heat_ok = self.j_min_ok <= phys["J"] <= self.j_max_ok
        return {
            "penetration_mm": round(penetration, 6),
            "ci_low_mm": round(penetration - ci_half, 6),
            "ci_high_mm": round(penetration + ci_half, 6),
            "ci_half_mm": round(ci_half, 6),
            "confidence": round(confidence, 6),
            "quality_confidence": round(quality_conf, 6),
            "physics": {"E": phys["E"], "J": phys["J"], "heat_ok": heat_ok},
            "model_version": self.version,
            "bias_mm": self.bias_mm,
        }


def classify(
    prediction: dict[str, Any],
    window: tuple[float, float] | list[float],
    model: JudgementModel,
) -> dict[str, Any]:
    """三段式判定 + 物理一致性校验 + 拒判。返回 verdict/rejected/untrusted/reason。"""
    lower, upper = float(window[0]), float(window[1])
    pred = float(prediction["penetration_mm"])
    conf = float(prediction["confidence"])
    phys = prediction["physics"]
    heat_ok = bool(phys["heat_ok"])
    j_val = phys.get("J")
    margin = model.ng_margin_ratio * max(abs(lower), 1e-9)

    in_window = lower <= pred <= upper
    if conf < model.confidence_threshold:
        return {
            "verdict": "REJECT", "rejected": True, "untrusted": False,
            "reason": f"low_confidence:{conf:.3f}<{model.confidence_threshold}",
        }

    # 物理一致性：回归熔深应与物理先验 0.03*J 同量级且热输入在合理区间，矛盾则判“不可信”
    phys_expected = 0.03 * float(j_val) if j_val is not None else None
    delta = abs(pred - phys_expected) if phys_expected is not None else float("inf")
    consistent = heat_ok and delta <= model.physics_tolerance_mm
    if not consistent:
        return {
            "verdict": "SUSPECT", "rejected": False, "untrusted": True,
            "reason": (
                f"physics_inconsistency:in_window={in_window},heat_ok={heat_ok},"
                f"J={j_val},delta={delta:.3f}"
            ),
        }

    if pred < lower - margin:
        return {"verdict": "NG", "rejected": False, "untrusted": False, "reason": "below_lower_limit"}
    if pred > upper + margin:
        return {"verdict": "NG", "rejected": False, "untrusted": False, "reason": "above_upper_limit"}
    if pred < lower or pred > upper:
        return {"verdict": "SUSPECT", "rejected": False, "untrusted": False, "reason": "near_window_boundary"}
    if conf < model.suspect_confidence:
        return {
            "verdict": "SUSPECT", "rejected": False, "untrusted": False,
            "reason": f"confidence_below_suspect_line:{conf:.3f}<{model.suspect_confidence}",
        }
    return {"verdict": "OK", "rejected": False, "untrusted": False, "reason": "in_window_confident"}
