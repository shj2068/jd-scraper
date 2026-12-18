"""运行反馈账本（只追加）。

反馈来源两类：
1) 编排器任务完成回调（observe_task）自动采集的任务结果/降级/预算/门控摘要与
   verify.done 验证结果；
2) 业务/测试/演示脚本通过 record_feedback 显式提交的反馈（如知识问答命中/不确定）。

反馈只记录、只读现役版本；不触发任何在线改写。候选生成/验证/转正均在离线/影子。
"""
from __future__ import annotations

import copy
import threading

from ..core.ids import new_id
from .schema import SlotSpec

_DEFAULTS: dict = {
    "feedback_id": "",
    "kind": "",
    "target": "",
    "slot_id": "",
    "trace_key": "",
    "evidence": "",
    "value": None,
    "agents": [],
    "agent": "",
    "task_kind": "",
    "event_type": "",
    "at_ms": None,
    "source": "api",
    "active_version": "",
    "active_versions": {},
    "note": "",
}


def record_matches_slot(record: dict, spec: SlotSpec) -> bool:
    """判断一条反馈是否与某槽位相关。"""
    explicit = record.get("slot_id") or ""
    if explicit:
        return explicit == spec.slot_id
    task_kind = record.get("task_kind") or ""
    if task_kind not in spec.feedback_task_keys:
        return False
    agents = record.get("agents") or []
    if isinstance(agents, str):
        agents = [agents]
    if not agents and record.get("agent"):
        agents = [record["agent"]]
    if spec.agent in agents:
        return True
    return not agents and record.get("target", "") in ("", spec.agent)


class FeedbackLedger:
    def __init__(self, clock=None):
        self.clock = clock
        self._records: list[dict] = []
        self._ids: set[str] = set()
        self._lock = threading.Lock()

    def _now(self) -> float:
        return self.clock.now_ms() if self.clock is not None else 0.0

    @staticmethod
    def _normalize(kind: str, payload: dict, at_ms: float | None) -> dict:
        if not kind:
            raise ValueError("反馈 kind 不能为空")
        rec = copy.deepcopy(_DEFAULTS)
        rec.update(copy.deepcopy(payload))
        rec["kind"] = str(kind)
        if isinstance(rec.get("agents"), str):
            rec["agents"] = [rec["agents"]]
        if rec.get("agents") is None:
            rec["agents"] = []
        if rec.get("at_ms") is None:
            rec["at_ms"] = at_ms if at_ms is not None else 0.0
        return rec

    def append(self, kind: str, **payload) -> dict:
        with self._lock:
            rec = self._normalize(kind, payload, self._now())
            if not rec.get("feedback_id"):
                rec["feedback_id"] = new_id("FB")
            fid = rec["feedback_id"]
            if fid in self._ids:
                raise ValueError(f"反馈编号重复: {fid}")
            self._ids.add(fid)
            self._records.append(copy.deepcopy(rec))
            return copy.deepcopy(rec)

    def append_existing(self, record: dict) -> dict:
        with self._lock:
            rec = copy.deepcopy(_DEFAULTS)
            rec.update(copy.deepcopy(record))
            fid = rec.get("feedback_id") or new_id("FB")
            if fid in self._ids:
                return copy.deepcopy(rec)
            rec["feedback_id"] = fid
            self._ids.add(fid)
            self._records.append(copy.deepcopy(rec))
            return copy.deepcopy(rec)

    def records(
        self,
        *,
        kind: str | None = None,
        slot_id: str | None = None,
        target: str | None = None,
        agent: str | None = None,
        task_kind: str | None = None,
    ) -> list[dict]:
        with self._lock:
            out = []
            for rec in self._records:
                if kind is not None and rec.get("kind") != kind:
                    continue
                if slot_id is not None and rec.get("slot_id") != slot_id:
                    continue
                if target is not None and rec.get("target") != target:
                    continue
                if task_kind is not None and rec.get("task_kind") != task_kind:
                    continue
                if agent is not None:
                    agents = rec.get("agents") or []
                    if agent not in agents and rec.get("agent") != agent:
                        continue
                out.append(copy.deepcopy(rec))
            return out

    def related_records(self, spec: SlotSpec) -> list[dict]:
        with self._lock:
            return [
                copy.deepcopy(rec)
                for rec in self._records
                if record_matches_slot(rec, spec)
            ]

    def count(self, *, kind: str | None = None) -> int:
        with self._lock:
            if kind is None:
                return len(self._records)
            return sum(1 for rec in self._records if rec.get("kind") == kind)

    def export_records(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._records)

    def load_records(self, records: list[dict]) -> None:
        with self._lock:
            self._records = []
            self._ids = set()
            for rec in records:
                rec_copy = copy.deepcopy(_DEFAULTS)
                rec_copy.update(copy.deepcopy(rec))
                if not rec_copy.get("feedback_id"):
                    rec_copy["feedback_id"] = new_id("FB")
                fid = rec_copy["feedback_id"]
                if fid in self._ids:
                    continue
                self._ids.add(fid)
                self._records.append(rec_copy)
