"""SA-02 判定（检测侧，小模型 + 机理，10–50ms，L1+ 判定）。

职责：在线熔深回归、机理一致性校验、三段式判定（合格/疑似/不合格）、
置信度与置信区间、拒判（信号丢失 >20% 或置信不足）、偏差 b 随结果上报。
唯一写者：焊缝档案的判定结论（四要素缺任一不得写入）。
"""
from __future__ import annotations

from typing import Any

from ..contracts import CURRENT_VERSIONS, make_message
from ..governance.trace import make_conclusion
from ..core.errors import NoActiveModelError, NoProcessCardError
from ..core.ids import new_evidence_id
from ..models.judgement import JudgementModel, classify
from ..models.physics import heat_input_pair
from .base import AgentResult, SubAgent

FEATURE_KEYS = (
    "keyhole_mean_mm", "keyhole_std_mm", "sample_count", "drop_count",
    "closure_rate", "spectrum_mean", "vision_width_mean_mm", "power_mean_kw",
)


class SA02Judgement(SubAgent):
    agent_id = "SA-02"
    name = "判定"
    question = "熔深是否合格"
    nominal_latency_ms = 35.0
    gpu_pct = 20.0
    uses_llm = False

    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        if task_input.get("kind") == "shadow_eval":
            if not (self.world.has("SA-02", "judge") or self.world.has("SA-02", "train_use")):
                return AgentResult(
                    status="denied",
                    annotation="权限拒绝：SA-02 在当前等级不具备影子评估能力",
                )
            bundle = task_input.get("bundle")
            if bundle is None:
                try:
                    bundle = self.world.models.get(str(task_input["candidate_version"]))
                except Exception as exc:  # noqa: BLE001
                    return AgentResult(status="error", annotation=f"候选版本不可读：{exc}")
            result = self.evaluate_shadow(bundle, task_input.get("samples") or [])
            return AgentResult(outputs={"shadow": result})
        if not self.world.has("SA-02", "judge"):
            return AgentResult(
                status="denied",
                annotation="权限拒绝：SA-02 在当前等级不具备 judge 能力（L0 仅观测）",
            )
        seam_id = task_input["seam_id"]
        trace_key = ctx.get("trace_key", "")
        task_id = ctx.get("task_id")
        features = task_input["features"]
        quality = task_input["quality"]
        context = task_input["context"]
        params = dict(context.get("params") or {})
        thickness = float(context["thickness_mm"])
        now = self.clock.now_ms()
        evidence_id = new_evidence_id()

        try:
            bundle = self.world.models.active_bundle()
        except NoActiveModelError as exc:
            return AgentResult(status="error", annotation=f"无现役模型版本：{exc}")
        model = JudgementModel.from_bundle(bundle)
        try:
            card = self.world.cards.get_active(
                context.get("material"), thickness, context.get("joint_type")
            )
        except NoProcessCardError as exc:
            return AgentResult(status="error", annotation=f"无生效工艺卡：{exc}")
        window = card["penetration_window_mm"]
        jcfg = bundle.get("judgement", {}) or {}
        threshold_version = str(
            bundle.get("threshold_version") or jcfg.get("threshold_version") or model.version
        )

        try:
            phys = heat_input_pair(params, thickness)
        except (KeyError, ValueError):
            phys = {"E": None, "J": None}

        rejected_input = bool(task_input.get("reject") or quality.get("reject"))
        if rejected_input:
            if features.get("keyhole_mean_mm") is not None:
                pred = model.predict(features, params, thickness, sensor_health=0.0)
                pred["confidence"] = 0.0
            else:
                pred = {
                    "penetration_mm": 0.0, "ci_low_mm": 0.0, "ci_high_mm": 0.0,
                    "confidence": 0.0, "physics": {**phys, "heat_ok": False},
                    "model_version": model.version, "bias_mm": model.bias_mm,
                }
            reason = (
                "signal_loss_above_20pct"
                if "signal_loss" in (quality.get("flags") or [])
                else "perception_rejected"
            )
            verdict = {"verdict": "REJECT", "rejected": True, "untrusted": False, "reason": reason}
        else:
            pred = model.predict(
                features, params, thickness,
                sensor_health=float(quality.get("sensor_health", 1.0)),
            )
            verdict = classify(pred, window, model)

        payload: dict[str, Any] = {
            "seam_id": seam_id,
            "penetration_mm": pred["penetration_mm"],
            "verdict": verdict["verdict"],
            "confidence": pred["confidence"],
            "ci_low_mm": pred["ci_low_mm"],
            "ci_high_mm": pred["ci_high_mm"],
            "model_version": pred["model_version"],
            "rejected": bool(verdict["rejected"]),
            "bias_mm": pred["bias_mm"],
            "sensor_health": float(quality.get("sensor_health", 0.0)),
            "threshold_version": threshold_version,
            "reason": verdict["reason"],
            "untrusted": bool(verdict["untrusted"]),
            "physics": pred["physics"],
            "features": {k: features.get(k) for k in FEATURE_KEYS},
            "disposition": "自动判定",
        }

        conclusion = make_conclusion(
            payload, producer="SA-02", contract_version=f"weld.result/{CURRENT_VERSIONS['weld.result']}",
            evidence_id=evidence_id, executed_at_ms=now, trace_key=trace_key,
        )
        self.world.archive.append_judgement(seam_id, conclusion, writer="SA-02", created_at_ms=now)

        message = make_message(
            "weld.result", CURRENT_VERSIONS["weld.result"], payload,
            producer="SA-02", trace_key=trace_key, seam_id=seam_id, task_id=task_id,
            created_at_ms=now, idempotency_key=f"weld.result:{seam_id}",
            evidence_id=evidence_id,
        )

        return AgentResult(
            outputs={
                "weld_result": payload,
                "conclusion": conclusion,
                "evidence_id": evidence_id,
                "verdict": payload["verdict"],
                "window_mm": list(window),
                "model_version": pred["model_version"],
            },
            messages=[message],
        )

    def evaluate_shadow(self, bundle: dict[str, Any], samples: list[dict[str, Any]]) -> dict[str, Any]:
        """离线/影子评估候选版本：在历史样本上计算 MAE 与一致率（不写产线）。"""
        model = JudgementModel.from_bundle(bundle)
        errors: list[float] = []
        agree = 0
        total = 0
        for s in samples or []:
            feats = s.get("features")
            params = s.get("params") or {}
            thickness = float(s.get("thickness_mm", 0.0))
            window = s.get("window_mm") or [0.0, float("inf")]
            measured = s.get("measured_mm", s.get("penetration_mm"))
            if not feats or measured is None:
                continue
            pred = model.predict(feats, params, thickness, sensor_health=float(feats.get("sensor_health", 1.0)))
            v = classify(pred, window, model)
            total += 1
            errors.append(abs(float(pred["penetration_mm"]) - float(measured)))
            expected = s.get("verdict")
            if expected is None or v["verdict"] == expected:
                agree += 1
        return {
            "evaluated": total,
            "mae_mm": round(sum(errors) / len(errors), 6) if errors else None,
            "agreement": round(agree / total, 4) if total else None,
            "model_version": model.version,
            "recommendation": (
                "进入灰度" if total > 0 and errors and sum(errors) / len(errors) <= 0.15 else "维持现役"
            ),
        }
