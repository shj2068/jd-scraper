"""候选生成器：有界确定性变异（阶段 1 默认）；LLM 提议器为后续阶段占位。

BoundedMutatorProposer 不调用任何模型/网络，仅依据槽位定义与反馈统计在安全
边界内生成候选：提示词保持全部占位符不变，仅在前后添加不改变结论的表述指引；
策略在 ±max_delta 与 [min,max] 内做小幅确定性调整。
"""
from __future__ import annotations

import copy
from typing import Any

from .schema import SlotSpec

# 每个提示词槽位的候选指引句（均不含禁用词、不改变结构化结论语义）
PROMPT_GUIDELINES: dict[str, tuple[str, ...]] = {
    "prompt:SA-03:8d_d4_d6": (
        "请依据结构化归因结果组织语言并保留证据引用，保持结论一致。",
        "请按归因类别与候选根因有序整理 D4–D6 文本，不改变结构化结论。",
    ),
    "prompt:SA-03:drift_review": (
        "请结合告警指标、阈值与严重度给出复核意见，并标注依据。",
        "请先陈述漂移证据再给出复核建议，不改变结构化告警字段。",
    ),
    "prompt:SA-06:8d_final": (
        "请严格沿用 SA-03 结构化结论成文，并保持 8D 结构完整。",
        "请基于候选根因与验证措施组织语言，逐项标注证据出处。",
    ),
    "prompt:SA-06:knowledge_qa": (
        "请仅依据检索出处作答并标注来源，无出处时回答不确定。",
        "请围绕命中条目组织答案并注明条款出处，不得补充无出处信息。",
    ),
}


class BoundedMutatorProposer:
    """确定性有界变异提议器。"""

    def propose(
        self,
        spec: SlotSpec,
        active_content: Any,
        feedback: list[dict],
        *,
        context: dict | None = None,
    ) -> list[dict]:
        context = context or {}
        if spec.kind == "prompt":
            return self._propose_prompt(spec, active_content, feedback, context)
        return self._propose_policy(spec, active_content, feedback, context)

    def _propose_prompt(
        self, spec: SlotSpec, active_content: str, feedback: list[dict], context: dict
    ) -> list[dict]:
        guidelines = PROMPT_GUIDELINES.get(spec.slot_id)
        if not guidelines:
            return []
        registry = context.get("registry")
        versions_count = len(registry.versions(spec.slot_id)) if registry is not None else 1
        start = max(0, versions_count - 1) % len(guidelines)
        evidence = [r.get("feedback_id", "") for r in feedback[-10:] if r.get("feedback_id")]
        proposals = []
        for offset in range(len(guidelines)):
            guideline = guidelines[(start + offset) % len(guidelines)]
            content = f"{guideline} {active_content}".strip()
            if content == active_content:
                continue
            proposals.append({
                "content": content,
                "rationale": (
                    f"{spec.name} 提示词候选：基于 {len(feedback)} 条相关反馈优化表述指引，"
                    "占位符与结构化结论保持不变"
                ),
                "evidence": evidence,
            })
            break
        return proposals

    def _propose_policy(
        self, spec: SlotSpec, active_content: float, feedback: list[dict], context: dict
    ) -> list[dict]:
        active = float(active_content)
        step = 0.02
        # 反馈可显式建议调整方向/步长（仍受 guard 边界与幅度约束）
        for rec in reversed(feedback):
            value = rec.get("value")
            if isinstance(value, dict):
                suggested = value.get("suggested_step")
                if suggested is None:
                    suggested = value.get("suggested_delta")
                if isinstance(suggested, (int, float)) and not isinstance(suggested, bool):
                    step = float(suggested)
                    break
        max_step = spec.max_delta if spec.max_delta is not None else abs(step)
        step = max(-max_step, min(max_step, step))
        if abs(step) < 1e-12:
            step = min(0.02, max_step)
        candidates = [active + step, active - step]
        min_v = spec.min_value if spec.min_value is not None else float("-inf")
        max_v = spec.max_value if spec.max_value is not None else float("inf")
        chosen = None
        for cand in candidates:
            cand = round(min(max_v, max(min_v, cand)), 6)
            if abs(cand - active) > 1e-12 and abs(cand - active) <= max_step + 1e-12:
                if spec.integer and not float(cand).is_integer():
                    cand = float(round(cand))
                if abs(cand - active) <= 1e-12:
                    continue
                chosen = cand
                break
        if chosen is None:
            return []
        evidence = [r.get("feedback_id", "") for r in feedback[-10:] if r.get("feedback_id")]
        return [{
            "content": chosen,
            "rationale": (
                f"{spec.name} 策略候选：基于 {len(feedback)} 条相关反馈将 "
                f"{active:g} 调整为 {chosen:g}（方向 {chosen - active:+.2f}，限幅 ±{max_step:g}）"
            ),
            "evidence": evidence,
        }]


class LLMProposer:
    """后续阶段：离线大模型提议器占位（阶段 1 不启用，不发起任何网络调用）。"""

    def propose(self, *args, **kwargs) -> list[dict]:
        raise NotImplementedError("LLMProposer 在阶段 1 未启用，默认使用 BoundedMutatorProposer")


__all__ = ["BoundedMutatorProposer", "LLMProposer", "PROMPT_GUIDELINES"]
