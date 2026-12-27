"""大模型网关（离线/非实时智能体专用）。

只有 SA-03 归因诊断、SA-06 报告与知识 允许调用大模型；SA-01/02/04/05/07/08 均不调用。
大模型不参与实时控制，也不做参数寻优的最终决策。
本实现提供确定性 stub：无需网络，调用次数计入预算账本，便于集成测试断言。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass
class LLMResponse:
    text: str
    task: str
    model: str = "deterministic-llm-stub"
    tokens: int = 0
    prompt_version: str = ""
    template_hash: str = ""


class DeterministicLLM:
    def __init__(self, clock=None):
        self.clock = clock
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def complete(
        self,
        *,
        agent: str,
        task: str,
        prompt: str,
        budget=None,
        prompt_version: str = "",
        template_hash: str = "",
    ) -> LLMResponse:
        if budget is not None:
            budget.charge_call("model", note=f"{agent}:{task}")
        text = self._render(task, prompt)
        resp = LLMResponse(
            text=text, task=task, tokens=max(1, len(prompt) // 4),
            prompt_version=prompt_version, template_hash=template_hash,
        )
        with self._lock:
            self.calls.append({
                "agent": agent,
                "task": task,
                "at_ms": self.clock.now_ms() if self.clock else None,
                "tokens": resp.tokens,
                "prompt_version": prompt_version,
                "template_hash": template_hash,
            })
        return resp

    @staticmethod
    def _render(task: str, prompt: str) -> str:
        head = " ".join((prompt or "").split())[:240]
        if task == "8d_d4_d6":
            return f"[8D D4–D6 候选根因排序（大模型整理，不改判）] {head}"
        if task == "8d_final":
            return f"[8D 成文（大模型组织语言，结论以 SA-03 结构化结果为准）] {head}"
        if task == "knowledge_qa":
            return f"[知识问答（仅依据检索出处作答，无出处即不确定）] {head}"
        if task == "drift_review":
            return f"[漂移复核意见] {head}"
        return f"[{task}] {head}"

    def call_count(self) -> int:
        with self._lock:
            return len(self.calls)

    def calls_by_agent(self) -> dict[str, int]:
        with self._lock:
            out: dict[str, int] = {}
            for c in self.calls:
                out[c["agent"]] = out.get(c["agent"], 0) + 1
            return out
