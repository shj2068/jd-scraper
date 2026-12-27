"""SA-03 归因诊断（离线/分钟级，L1+ 归因，唯一允许用大模型的子体之一，≤6 次含工具）。

归因五步：识别（前后各 20 条特征分布）→ 决策（参数窗口→来料批次→设备侧信号→历史失效模式）
→ 执行（8D 初稿 D1–D3 自动填、D4–D6 候选根因排序）→ 验证 → 沉淀（写回失效模式库，由 SA-06 成文）。
裁决规则：判来料/非参数原因时，SA-04 不得调参（非参数原因未排除前禁止调参）。
"""
from __future__ import annotations

import copy
from typing import Any

from ..contracts import CURRENT_VERSIONS, make_message
from ..core.errors import NoProcessCardError
from ..core.ids import new_evidence_id
from ..governance.redlines import BIAS_LIMIT_MM
from ..models.physics import normalized_heat_input
from .base import AgentResult, SubAgent

NEIGHBOR_WINDOW = 20
J_DEVIATION_THRESHOLD = 0.03

_REASON_HINTS = {
    "below_lower_limit": "熔深不足 未熔透",
    "above_upper_limit": "过熔透 热输入过高",
    "near_window_boundary": "熔深边界 波动",
}


class SA03Attribution(SubAgent):
    agent_id = "SA-03"
    name = "归因诊断"
    question = "为什么"
    nominal_latency_ms = 20_000.0
    gpu_pct = 20.0
    uses_llm = True

    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        kind = task_input.get("kind", "anomaly")
        if kind == "drift":
            if not self.world.has("SA-03", "attribute"):
                return AgentResult(status="denied", annotation="权限拒绝：SA-03 不具备 attribute 能力")
            attr = self._attribute_drift(task_input["alert"], ctx)
            return AgentResult(outputs={"attribution": attr, "recommendation": attr["recommendation"]})
        if not self.world.has("SA-03", "attribute"):
            return AgentResult(status="denied", annotation="权限拒绝：SA-03 不具备 attribute 能力")

        prior = task_input.get("prior_attribution")
        if prior:
            return AgentResult(
                outputs={"attribution": copy.deepcopy(prior)},
                notes=["reused_prior_attribution"],
            )

        seam_id = task_input["seam_id"]
        weld = task_input.get("weld_result") or {}
        context = task_input.get("context") or {}
        features = task_input.get("features") or {}
        trace_key = ctx.get("trace_key", "")
        budget = ctx.get("budget")
        evidence_id = new_evidence_id()
        now = self.clock.now_ms()

        material = context.get("material")
        thickness = context.get("thickness_mm")
        joint = context.get("joint_type")
        params = dict(context.get("params") or {})
        verdict = weld.get("verdict")
        reason = str(weld.get("reason", ""))
        bias_mm = weld.get("bias_mm")
        sensor_health = float(weld.get("sensor_health", 1.0) or 0.0)
        untrusted = bool(weld.get("untrusted"))

        # 步骤 1：识别（前后各 20 条特征分布 → 孤立异常 / 渐进漂移）
        temporal = self._temporal(seam_id, material, thickness, joint, features)

        # 步骤 2：决策（按固定顺序：检测不可信 → 参数窗口 → 来料批次 → 设备侧 → 历史失效模式）
        detection_untrusted = (
            (bias_mm is not None and abs(float(bias_mm)) > BIAS_LIMIT_MM)
            or sensor_health < 0.5
            or untrusted
        )
        card = None
        try:
            card = self.world.cards.get_active(material, thickness, joint)
        except NoProcessCardError:
            card = None

        category = "unattributable"
        root_causes: list[dict[str, Any]] = []
        decision_notes: list[str] = []

        if detection_untrusted:
            category = "detection"
            root_causes.append({
                "cause": "检测不可信（偏差超限/传感健康度低/回归与机理矛盾）",
                "category": "detection",
                "score": 0.9,
                "evidence": {"bias_mm": bias_mm, "sensor_health": sensor_health, "untrusted": untrusted},
            })
            decision_notes.append(f"检测侧：bias_mm={bias_mm}, sensor_health={sensor_health}, untrusted={untrusted}")
        else:
            out_of_window = []
            j_dev_pct = None
            if card is not None:
                windows = card.get("param_windows", {}) or {}
                for dim, value in params.items():
                    win = windows.get(dim)
                    if win is not None and (value < win[0] - 1e-9 or value > win[1] + 1e-9):
                        out_of_window.append({"param": dim, "value": value, "window": list(win)})
                try:
                    baseline = card.get("baseline_params", {}) or {}
                    j_now = normalized_heat_input(params["power_kw"], params["speed_m_per_min"], float(thickness))
                    j_base = normalized_heat_input(
                        baseline["power_kw"], baseline["speed_m_per_min"], float(thickness)
                    )
                    if j_base > 0:
                        j_dev_pct = round((j_now - j_base) / j_base * 100.0, 3)
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    j_dev_pct = None
            if out_of_window or (j_dev_pct is not None and abs(j_dev_pct) > J_DEVIATION_THRESHOLD * 100.0):
                category = "parameter"
                root_causes.append({
                    "cause": "工艺参数偏离基线/工艺窗口（热输入偏离 %.2f%%）" % (j_dev_pct or 0.0),
                    "category": "parameter",
                    "score": 0.85,
                    "evidence": {"out_of_window": out_of_window, "j_deviation_pct": j_dev_pct, "params": params},
                })
                decision_notes.append(f"参数窗口：越窗={len(out_of_window)}，热输入偏离={j_dev_pct}%")
            else:
                batch = context.get("batch_id")
                prev_batch = temporal.get("prev_batch_id")
                if batch and prev_batch and batch != prev_batch:
                    category = "incoming_material"
                    root_causes.append({
                        "cause": "来料批次变更（批次号 %s → %s）" % (prev_batch, batch),
                        "category": "incoming_material",
                        "score": 0.75,
                        "evidence": {"batch_id": batch, "prev_batch_id": prev_batch},
                    })
                    decision_notes.append(f"来料批次：{prev_batch} → {batch}")
                elif (context.get("equipment_state") not in (None, "", "normal")) or (
                    features.get("gas_flow_mean_lpm") is not None
                    and float(features["gas_flow_mean_lpm"]) < 15.0
                ):
                    category = "equipment"
                    ev = {"equipment_state": context.get("equipment_state")}
                    if features.get("gas_flow_mean_lpm") is not None:
                        ev["gas_flow_mean_lpm"] = features["gas_flow_mean_lpm"]
                    root_causes.append({
                        "cause": f"设备侧信号异常（{context.get('equipment_state') or '保护气流量偏低'}）",
                        "category": "equipment", "score": 0.7, "evidence": ev,
                    })
                    decision_notes.append("设备侧信号异常")
                else:
                    hint = _REASON_HINTS.get(reason, reason)
                    hits = self.world.failure_modes.search(hint) if hint else []
                    if hits:
                        hit = hits[0]
                        category = str(hit.get("attribution_category") or "unattributable")
                        root_causes.append({
                            "cause": f"历史失效模式 {hit.get('mode_code')} {hit.get('name', '')}：{hit.get('root_cause', '')}",
                            "category": category, "score": 0.6,
                            "evidence": {"mode_code": hit.get("mode_code"), "clause_ref": hit.get("clause_ref")},
                        })
                        decision_notes.append(f"命中失效模式库：{hit.get('mode_code')}")
                    else:
                        decision_notes.append("各分支均无证据命中 → 不可归因")

        if category == "unattributable" and not root_causes:
            root_causes.append({
                "cause": "不可归因（证据不足，建议补采金相并人工复核）",
                "category": "unattributable", "score": 0.3, "evidence": {},
            })

        is_parameter = (category == "parameter") and not detection_untrusted
        verdict_txt = verdict or "UNKNOWN"
        containment = (
            "冻结该工况参数自动写入并人工复核样本"
            if (is_parameter or detection_untrusted)
            else "标记该焊缝转人工复检，暂停该工况自动调参直至非参数原因排除"
        )

        # 步骤 3：执行（D1–D3 自动填；D4–D6 大模型组织语言，不改判）
        prompt_vars = {
            "seam_id": seam_id, "verdict": verdict_txt, "category": category,
            "causes": [c["cause"] for c in root_causes], "pattern": temporal["pattern"],
        }
        prompt_registry = getattr(self.world, "prompts", None)
        if prompt_registry is not None:
            rendered = prompt_registry.render("SA-03", "8d_d4_d6", **prompt_vars)
            prompt = rendered.text
            prompt_version = rendered.version_id
            template_hash = rendered.template_hash
        else:
            prompt = (
                f"seam={seam_id} verdict={verdict_txt} category={category} "
                f"causes={[c['cause'] for c in root_causes]} pattern={temporal['pattern']}"
            )
            prompt_version, template_hash = "", ""
        llm_text = self.world.llm.complete(
            agent="SA-03", task="8d_d4_d6", prompt=prompt, budget=budget,
            prompt_version=prompt_version, template_hash=template_hash,
        ).text
        draft_8d = {
            "D1": f"成立小组：SA-03 归因诊断（trace_key={trace_key}）",
            "D2": (
                f"问题描述：焊缝 {seam_id} 判定 {verdict_txt}，熔深 {weld.get('penetration_mm')} mm，"
                f"置信度 {weld.get('confidence')}，原因 {reason}"
            ),
            "D3": f"临时遏制：{containment}",
            "D4": llm_text,
            "D5": "候选根因（按可能性排序）：" + "；".join(
                f"{i + 1}. {c['cause']}（score={c['score']}）" for i, c in enumerate(root_causes)
            ),
            "D6": "验证与纠正措施：待现场复核/金相回标确认后，由 SA-06 成文并沉淀失效模式库",
        }
        five_step = [
            {"step": "1_识别", "output": temporal},
            {"step": "2_决策", "output": {"category": category, "notes": decision_notes}},
            {"step": "3_执行", "output": {"draft_8d_filled": ["D1", "D2", "D3"], "llm_enriched": ["D4", "D5", "D6"]}},
            {"step": "4_验证", "output": "待下一缝/金相回标验证"},
            {"step": "5_沉淀", "output": "由 SA-06 写入失效模式库"},
        ]

        attribution: dict[str, Any] = {
            "kind": "anomaly",
            "seam_id": seam_id,
            "verdict": verdict,
            "category": category,
            "is_parameter": is_parameter,
            "detection_untrusted": detection_untrusted,
            "confidence": 0.85 if category != "unattributable" else 0.3,
            "root_causes": root_causes,
            "temporal_pattern": temporal["pattern"],
            "temporal": temporal,
            "five_step": five_step,
            "draft_8d": draft_8d,
            "evidence_id": evidence_id,
            "executed_at_ms": now,
            "trusted": True,
        }
        return AgentResult(
            outputs={"attribution": attribution},
            notes=decision_notes,
        )

    # -- 辅助 ---------------------------------------------------------------
    def _temporal(self, seam_id, material, thickness, joint, features) -> dict[str, Any]:
        rows = self.world.archive.search(filters={
            "material": material, "thickness_mm": thickness, "joint_type": joint,
        })
        ids = [r["seam_id"] for r in rows]
        idx = ids.index(seam_id) if seam_id in ids else len(rows)
        prev = rows[max(0, idx - NEIGHBOR_WINDOW):idx]
        nxt = rows[idx + 1:idx + 1 + NEIGHBOR_WINDOW]
        prev_verdicts = [r.get("verdict") for r in prev]
        abnormal_prev = [v for v in prev_verdicts if v in ("NG", "SUSPECT")]
        pattern = "渐进漂移" if len(abnormal_prev) >= 2 else "孤立异常"
        prev_pens = [r.get("penetration_mm") for r in prev if r.get("penetration_mm") is not None]
        return {
            "pattern": pattern,
            "prev_count": len(prev),
            "next_count": len(nxt),
            "prev_verdicts": prev_verdicts,
            "abnormal_prev_count": len(abnormal_prev),
            "prev_penetration_mean": round(sum(prev_pens) / len(prev_pens), 4) if prev_pens else None,
            "prev_batch_id": (prev[-1].get("context") or {}).get("batch_id") if prev else None,
            "window": NEIGHBOR_WINDOW,
        }

    def _attribute_drift(self, alert: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        metric = str(alert.get("metric", ""))
        severity = str(alert.get("severity", "medium"))
        value = alert.get("value")
        threshold = alert.get("threshold")
        if any(k in metric for k in ("bias", "sensor", "health")):
            category = "detection"
            recommendation = "退回重标定"
            cause = "检测侧偏差/传感健康度漂移，需金相复核并重标定"
        elif any(k in metric for k in ("confidence", "reject")):
            category = "model_drift"
            recommendation = "退回重标定" if severity == "high" else "阈值调整建议"
            cause = "判定置信度/拒判率漂移，模型或阈值与当前工况失配"
        elif any(k in metric for k in ("penetration", "drift")):
            category = "model_drift"
            recommendation = "退回重标定" if severity == "high" else "阈值调整建议"
            cause = "熔深分布漂移，可能由工况变化或模型退化引起"
        else:
            category = "model_drift"
            recommendation = "阈值调整建议"
            cause = f"指标 {metric} 漂移"
        trace_key = ctx.get("trace_key", "")
        budget = ctx.get("budget")
        prompt_vars = {
            "metric": metric, "value": value, "threshold": threshold,
            "severity": severity, "category": category,
        }
        prompt_registry = getattr(self.world, "prompts", None)
        if prompt_registry is not None:
            rendered = prompt_registry.render("SA-03", "drift_review", **prompt_vars)
            drift_prompt = rendered.text
            prompt_version = rendered.version_id
            template_hash = rendered.template_hash
        else:
            drift_prompt = (
                f"alert metric={metric} value={value} threshold={threshold} "
                f"severity={severity} category={category}"
            )
            prompt_version, template_hash = "", ""
        llm_text = self.world.llm.complete(
            agent="SA-03", task="drift_review",
            prompt=drift_prompt,
            budget=budget,
            prompt_version=prompt_version, template_hash=template_hash,
        ).text
        root_causes = [{
            "cause": cause, "category": category, "score": 0.8,
            "evidence": {"metric": metric, "value": value, "threshold": threshold, "severity": severity},
        }]
        return {
            "kind": "drift",
            "category": category,
            "recommendation": recommendation,
            "confidence": 0.8,
            "is_parameter": False,
            "detection_untrusted": category == "detection",
            "root_causes": root_causes,
            "temporal_pattern": "渐进漂移（漂移告警触发）",
            "alert": copy.deepcopy(alert),
            "five_step": [
                {"step": "1_识别", "output": {"metric": metric, "value": value, "threshold": threshold}},
                {"step": "2_决策", "output": {"category": category, "recommendation": recommendation}},
                {"step": "3_执行", "output": {"llm_review": llm_text}},
                {"step": "4_验证", "output": "待重标定/阈值调整后复评"},
                {"step": "5_沉淀", "output": "由 SA-06 成文并沉淀"},
            ],
            "draft_8d": {
                "D1": f"成立小组：模型复核（trace_key={trace_key}）",
                "D2": f"问题描述：漂移告警 metric={metric} value={value} threshold={threshold} severity={severity}",
                "D3": f"临时遏制：建议 {recommendation}",
                "D4": llm_text,
                "D5": cause,
                "D6": "待 SA-06 成文与重标定/阈值调整验证",
            },
            "note": "drift",
        }


def make_drift_message(alert_payload: dict[str, Any], *, producer: str, trace_key: str,
                       task_id: str | None, created_at_ms: float, evidence_id: str | None = None):
    return make_message(
        "drift.alert", CURRENT_VERSIONS["drift.alert"], alert_payload,
        producer=producer, trace_key=trace_key, task_id=task_id,
        created_at_ms=created_at_ms,
        idempotency_key=f"drift.alert:{alert_payload.get('alert_id')}",
        evidence_id=evidence_id,
    )
