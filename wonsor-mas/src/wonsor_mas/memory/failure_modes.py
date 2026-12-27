"""失效模式库（共享资产 3）：主键 模式编号；写者 SA-03 / SA-06；永久保留。"""
from __future__ import annotations

import copy
from typing import Any

from ..core.errors import DuplicateRecordError
from .base import AppendOnlyStore, StoreRecord


class FailureModeLibrary(AppendOnlyStore):
    def __init__(self):
        super().__init__(
            "failure_mode_library",
            writers=("SA-03", "SA-06"),
            retention="永久",
            description="失效模式库：失效模式、根因、对策与出处（只追加，纠错追加记录）",
        )

    def _authorize(self, writer: str, kind: str) -> None:
        if writer not in ("SA-03", "SA-06"):
            from ..core.errors import SingleWriterViolation
            raise SingleWriterViolation(
                f"failure_mode_library: 写者 {writer} 无权写入（授权写者: SA-03, SA-06）"
            )

    def add_entry(
        self,
        *,
        writer: str,
        mode_code: str,
        entry: dict[str, Any],
        evidence_id: str,
        contract_version: str = "internal.failure_mode/1.0",
        executed_at_ms: float,
        created_at_ms: float | None = None,
        trace_key: str | None = None,
    ) -> StoreRecord:
        with self._lock:
            for r in self._records:
                if r.kind == "entry" and r.key == mode_code:
                    raise DuplicateRecordError(
                        f"失效模式 {mode_code} 已存在：只追加不改写，请追加纠正记录"
                    )
        data = {"mode_code": mode_code, **copy.deepcopy(entry)}
        return self._append(
            key=mode_code,
            kind="entry",
            writer=writer,
            data=data,
            created_at_ms=float(created_at_ms if created_at_ms is not None else executed_at_ms),
            evidence_id=evidence_id,
            contract_version=contract_version,
            executed_at_ms=executed_at_ms,
            trace_key=trace_key,
        )

    def entries(self) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        out: list[dict[str, Any]] = []
        for r in self.raw_records():
            if r.kind == "entry":
                d = {
                    "record_id": r.record_id,
                    "seq": r.seq,
                    "writer": r.writer,
                    "evidence_id": r.evidence_id,
                    "executed_at_ms": r.executed_at_ms,
                    "corrections": [],
                    **copy.deepcopy(r.data),
                }
                by_id[r.record_id] = d
                out.append(d)
            elif r.kind == "entry.correction":
                target = by_id.get(r.correction_of or "")
                if target is None:
                    continue
                corrected = r.data.get("corrected_fields", {})
                target.update(copy.deepcopy(corrected))
                target["corrections"].append({
                    "record_id": r.record_id,
                    "reason": r.reason,
                    "writer": r.writer,
                })
        return [copy.deepcopy(d) for d in out]

    def get(self, mode_code: str) -> dict[str, Any] | None:
        for e in self.entries():
            if e.get("mode_code") == mode_code:
                return e
        return None

    def search(self, query: str) -> list[dict[str, Any]]:
        """按关键词匹配失效模式条目（关键词、名称、症状、根因、对策、条款）。"""
        q = (query or "").lower()
        hits = []
        for e in self.entries():
            fields: list[str] = []
            for key in ("mode_code", "name", "category", "root_cause", "countermeasure", "clause_ref", "description"):
                v = e.get(key)
                if isinstance(v, str):
                    fields.append(v)
            for key in ("keywords", "symptoms", "source_refs"):
                v = e.get(key)
                if isinstance(v, (list, tuple)):
                    fields.extend(str(x) for x in v)
            blob = " ".join(fields).lower()
            terms = [t for t in q.replace("，", " ").replace(",", " ").split() if t]
            if terms and all(t in blob for t in terms):
                hits.append(copy.deepcopy(e))
            elif q and q in blob:
                hits.append(copy.deepcopy(e))
        return hits
