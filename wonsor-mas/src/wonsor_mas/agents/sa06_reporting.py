"""SA-06 报告与知识（人机交互侧，分钟级，L1+ 成文，唯一允许用大模型的子体之一，≤4 次含工具）。

- 8D 成文：以 SA-03 结构化结论为准，大模型只组织语言、不得改判（越权改判抛 ConclusionOverrideError）；
- 知识沉淀：写入失效模式库（SA-03/SA-06 为授权写者）；
- 知识问答：带出处回答，无出处即回答“不确定”。
"""
from __future__ import annotations

from typing import Any

from ..contracts import CURRENT_VERSIONS, make_message
from ..core.errors import ConclusionOverrideError, DuplicateRecordError
from ..core.ids import new_evidence_id
from .base import AgentResult, SubAgent

KNOWLEDGE_CITATION_TOP_K = 3


class SA06Reporting(SubAgent):
    agent_id = "SA-06"
    name = "报告与知识"
    question = "怎么让人看懂、怎么沉淀"
    nominal_latency_ms = 6000.0
    gpu_pct = 10.0
    uses_llm = True

    def _citation_top_k(self) -> int:
        return int(self.policy_value(
            "policy:SA-06:knowledge_citation_top_k",
            KNOWLEDGE_CITATION_TOP_K,
            min_value=1,
            max_value=5,
            integer=True,
        ))

    # ------------------------------------------------------------------ 分发
    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        kind = task_input.get("kind")
        budget = ctx.get("budget")
        trace_key = ctx.get("trace_key", "")
        task_id = ctx.get("task_id")
        if kind == "qa":
            res = self.knowledge_qa(
                task_input["query"], task_input.get("requester", "operator"),
                budget=budget, trace_key=trace_key, task_id=task_id,
            )
            citations = list(res.outputs.get("citations") or [])
            library_count = sum(
                1 for c in citations
                if isinstance(c, dict) and c.get("source") == "failure_mode_library"
            )
            self.note_task_evidence(ctx, "sa06", {
                "top_k": self._citation_top_k(),
                "citation_count": len(citations),
                "library_citation_count": library_count,
                "certain": bool(res.outputs.get("certain")),
            })
            return res
        if kind == "finalize_8d":
            return self.finalize_8d(
                task_input["attribution"], seam_id=task_input["seam_id"],
                context=task_input.get("context"), disposition=task_input.get("disposition", ""),
                budget=budget, trace_key=trace_key, task_id=task_id,
                override_verdict=task_input.get("override_verdict"),
            )
        if kind == "weekly":
            res = self.world.tools.invoke(
                "report_render", "SA-06",
                {"template": "weekly", "fields": {"title": task_input.get("title", "周报"), **(task_input.get("fields") or {})}},
                budget=budget, trace_key=trace_key,
            )
            return AgentResult(outputs={"markdown": (res.data or {}).get("markdown", "") if res.ok else ""})
        return AgentResult(status="error", annotation=f"SA-06 未知任务类型: {kind}")

    # ------------------------------------------------------------ 8D 成文
    def finalize_8d(self, attribution: dict[str, Any], *, seam_id: str,
                    context: dict[str, Any] | None = None, disposition: str = "",
                    budget=None, trace_key: str = "", task_id: str | None = None,
                    override_verdict: str | None = None) -> AgentResult:
        if not self.world.has("SA-06", "author_report"):
            return AgentResult(status="denied", annotation="权限拒绝：SA-06 在当前等级不可成文")

        # 硬约束：SA-06 只能组织语言，不得修改 SA-03 的结构化结论
        structured_verdict = attribution.get("verdict")
        if override_verdict is not None and override_verdict != structured_verdict:
            raise ConclusionOverrideError(
                f"SA-06 不得修改 SA-03 结构化结论：{structured_verdict!r} → {override_verdict!r}"
            )
        if attribution.get("override_verdict") is not None and attribution["override_verdict"] != structured_verdict:
            raise ConclusionOverrideError("SA-06 不得修改 SA-03 结构化结论（attribution.override_verdict）")

        draft = dict(attribution.get("draft_8d") or {})
        root_causes = attribution.get("root_causes") or []
        category = attribution.get("category", "unknown")
        causes_txt = "；".join(
            f"{i + 1}. {c.get('cause')}（score={c.get('score')}）" for i, c in enumerate(root_causes)
        ) or "不可归因"

        prompt_vars = {
            "seam_id": seam_id, "verdict": structured_verdict,
            "category": category, "causes": causes_txt,
        }
        prompt_registry = getattr(self.world, "prompts", None)
        if prompt_registry is not None:
            rendered = prompt_registry.render("SA-06", "8d_final", **prompt_vars)
            final_prompt = rendered.text
            prompt_version = rendered.version_id
            template_hash = rendered.template_hash
        else:
            final_prompt = (
                f"seam={seam_id} verdict={structured_verdict} "
                f"category={category} causes={causes_txt}"
            )
            prompt_version, template_hash = "", ""
        llm_text = self.world.llm.complete(
            agent="SA-06", task="8d_final",
            prompt=final_prompt,
            budget=budget,
            prompt_version=prompt_version, template_hash=template_hash,
        ).text

        d4 = draft.get("D4") or llm_text
        fields: dict[str, str] = {
            "title": f"焊缝 {seam_id} 熔深异常 8D 报告",
            "D1": draft.get("D1") or "成立小组：SA-03 归因诊断 / SA-04 调参 / SA-06 报告",
            "D2": draft.get("D2") or (
                f"问题描述：焊缝 {seam_id} 判定 {structured_verdict}，归因类别 {category}"
            ),
            "D3": draft.get("D3") or f"临时遏制：{disposition or '转人工复检，暂停该工况自动调参'}",
            "D4": f"{d4}\n（成文整理：{llm_text}）",
            "D5": draft.get("D5") or f"候选根因：{causes_txt}",
            "D6": draft.get("D6") or "验证与纠正措施：现场复核与金相回标确认后关闭",
            "D7": "预防再发：将根因与对策固化入失效模式库，纳入标定样本复评与抽检计划",
            "D8": "小组表彰：结案后由质量部门确认",
        }
        res = self.world.tools.invoke(
            "report_render", "SA-06", {"template": "8d", "fields": fields},
            budget=budget, trace_key=trace_key,
        )
        markdown = (res.data or {}).get("markdown", "") if res.ok else ""

        mode_code = "FM-8D-" + str(seam_id).replace("#", "-")
        entry = {
            "name": f"8D 沉淀：{category} 类异常（{seam_id}）",
            "category": category,
            "attribution_category": category,
            "root_cause": root_causes[0].get("cause") if root_causes else "不可归因",
            "countermeasure": "按 8D 报告执行遏制与纠正措施，并纳入抽检加严计划",
            "clause_ref": "",
            "keywords": [category, "8D", str(seam_id)] + [
                str(c.get("cause", ""))[:16] for c in root_causes
            ],
            "symptoms": [str(attribution.get("temporal_pattern", ""))],
            "source_refs": [str(attribution.get("evidence_id") or ""), seam_id],
            "seam_id": seam_id,
            "eight_d": fields,
        }
        written = False
        if self.world.failure_modes.get(mode_code) is None:
            try:
                self.world.failure_modes.add_entry(
                    writer="SA-06", mode_code=mode_code, entry=entry,
                    evidence_id=new_evidence_id(), executed_at_ms=self.clock.now_ms(),
                    trace_key=trace_key,
                )
                written = True
            except DuplicateRecordError:
                pass
        citations = [{
            "type": "seam", "ref": seam_id,
            "evidence_id": attribution.get("evidence_id"),
        }]
        return AgentResult(outputs={
            "eight_d_markdown": markdown,
            "eight_d_fields": fields,
            "knowledge_entry": entry,
            "knowledge_mode_code": mode_code,
            "knowledge_written": written,
            "citations": citations,
            "category": category,
            "verdict": structured_verdict,
        })

    # ------------------------------------------------------------ 知识问答
    def knowledge_qa(self, query: str, requester: str = "operator", *,
                     budget=None, trace_key: str = "", task_id: str | None = None) -> AgentResult:
        if not (
            self.world.has("SA-06", "readonly") or self.world.has("SA-06", "author_report")
        ):
            return AgentResult(status="denied", annotation="权限拒绝：SA-06 不可读取知识库")

        hits = self.world.failure_modes.search(query)
        if not hits:
            payload = {"answer": "不确定：知识库中未找到可引用出处。", "certain": False, "citations": []}
            now = self.clock.now_ms()
            msg = make_message(
                "knowledge.answer", CURRENT_VERSIONS["knowledge.answer"], payload,
                producer="SA-06", trace_key=trace_key, task_id=task_id, created_at_ms=now,
                idempotency_key=f"knowledge.answer:{new_evidence_id()}",
                evidence_id=new_evidence_id(),
            )
            return AgentResult(
                outputs={"answer": payload, "certain": False, "citations": []},
                messages=[msg],
            )

        citations: list[dict[str, Any]] = []
        top_k = self._citation_top_k()
        for h in hits[:top_k]:
            citations.append({
                "source": "failure_mode_library",
                "mode_code": h.get("mode_code"),
                "name": h.get("name"),
                "clause_ref": h.get("clause_ref", ""),
                "evidence_id": h.get("evidence_id"),
            })
        # 检索相关焊缝档案（工具调用计入“知识问答”预算：≤2 次含工具）
        res = self.world.tools.invoke(
            "archive_search", "SA-06", {"filters": {}, "limit": 3},
            budget=budget, trace_key=trace_key,
        )
        if res.ok:
            for r in (res.data or {}).get("results", [])[:2]:
                citations.append({
                    "source": "weld_archive", "seam_id": r.get("seam_id"),
                    "verdict": r.get("verdict"), "model_version": r.get("model_version"),
                })
        top = hits[0]
        prompt_vars = {
            "query": query, "mode_code": top.get("mode_code"),
            "name": top.get("name"), "root_cause": top.get("root_cause"),
        }
        prompt_registry = getattr(self.world, "prompts", None)
        if prompt_registry is not None:
            rendered = prompt_registry.render("SA-06", "knowledge_qa", **prompt_vars)
            qa_prompt = rendered.text
            prompt_version = rendered.version_id
            template_hash = rendered.template_hash
        else:
            qa_prompt = (
                f"query={query} top={top.get('mode_code')} {top.get('name')} "
                f"root_cause={top.get('root_cause')}"
            )
            prompt_version, template_hash = "", ""
        llm_text = self.world.llm.complete(
            agent="SA-06", task="knowledge_qa",
            prompt=qa_prompt,
            budget=budget,
            prompt_version=prompt_version, template_hash=template_hash,
        ).text
        answer = (
            f"根据失效模式库 {top.get('mode_code')}（{top.get('name')}）："
            f"可能原因：{top.get('root_cause')}；建议：{top.get('countermeasure')}。"
            f"出处条款：{top.get('clause_ref') or '失效模式库条目'}。"
        )
        payload = {"answer": answer, "certain": True, "citations": citations}
        now = self.clock.now_ms()
        msg = make_message(
            "knowledge.answer", CURRENT_VERSIONS["knowledge.answer"], payload,
            producer="SA-06", trace_key=trace_key, task_id=task_id, created_at_ms=now,
            idempotency_key=f"knowledge.answer:{new_evidence_id()}",
            evidence_id=new_evidence_id(),
        )
        return AgentResult(
            outputs={"answer": payload, "certain": True, "citations": citations, "llm_note": llm_text},
            messages=[msg],
        )

    def weekly_report(self, title: str, fields: dict[str, Any], *, budget=None,
                      trace_key: str = "") -> str:
        res = self.world.tools.invoke(
            "report_render", "SA-06", {"template": "weekly", "fields": {"title": title, **fields}},
            budget=budget, trace_key=trace_key,
        )
        return (res.data or {}).get("markdown", "") if res.ok else ""
