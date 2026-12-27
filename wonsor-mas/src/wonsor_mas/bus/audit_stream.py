"""审计流：WORM（一次写多次读）只追加、不允许丢弃、保留 ≥3 年、哈希链防篡改。"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass, field
from typing import Any

from ..core.ids import new_record_id

_GENESIS = "0" * 64


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


@dataclass(frozen=True)
class AuditRecord:
    seq: int
    record_id: str
    actor: str
    action: str
    trace_key: str
    evidence_id: str
    contract_version: str
    executed_at_ms: float
    recorded_at_ms: float
    detail: dict[str, Any] = field(default_factory=dict)
    prev_hash: str = ""
    record_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "record_id": self.record_id,
            "actor": self.actor,
            "action": self.action,
            "trace_key": self.trace_key,
            "evidence_id": self.evidence_id,
            "contract_version": self.contract_version,
            "executed_at_ms": self.executed_at_ms,
            "recorded_at_ms": self.recorded_at_ms,
            "detail": copy.deepcopy(self.detail),
            "prev_hash": self.prev_hash,
            "record_hash": self.record_hash,
        }


class AuditStream:
    """审计流（表 6-1）：全量留痕，不允许删除或丢弃。"""

    def __init__(self, clock, retention_years: int = 3):
        self.clock = clock
        self.retention_years = retention_years
        self._records: list[AuditRecord] = []
        self._prev_hash = _GENESIS
        self._lock = threading.RLock()

    @staticmethod
    def _hash_of(body: dict[str, Any], prev_hash: str) -> str:
        return hashlib.sha256((prev_hash + "|" + _canonical(body)).encode("utf-8")).hexdigest()

    def append(
        self,
        actor: str,
        action: str,
        *,
        trace_key: str = "",
        evidence_id: str = "",
        contract_version: str = "audit.record/1.0",
        executed_at_ms: float | None = None,
        detail: dict[str, Any] | None = None,
    ) -> AuditRecord:
        with self._lock:
            seq = len(self._records) + 1
            now = self.clock.now_ms()
            ex = now if executed_at_ms is None else float(executed_at_ms)
            body = {
                "seq": seq,
                "actor": actor,
                "action": action,
                "trace_key": trace_key,
                "evidence_id": evidence_id,
                "contract_version": contract_version,
                "executed_at_ms": ex,
                "recorded_at_ms": now,
                "detail": copy.deepcopy(detail or {}),
            }
            h = self._hash_of(body, self._prev_hash)
            rec = AuditRecord(
                seq=seq,
                record_id=new_record_id("AUD"),
                actor=actor,
                action=action,
                trace_key=trace_key,
                evidence_id=evidence_id,
                contract_version=contract_version,
                executed_at_ms=ex,
                recorded_at_ms=now,
                detail=copy.deepcopy(detail or {}),
                prev_hash=self._prev_hash,
                record_hash=h,
            )
            self._records.append(rec)
            self._prev_hash = h
            return rec

    def count(self) -> int:
        with self._lock:
            return len(self._records)

    def records(self) -> list[AuditRecord]:
        with self._lock:
            return copy.deepcopy(self._records)

    def by_seq(self, seq: int) -> AuditRecord | None:
        with self._lock:
            if 1 <= seq <= len(self._records):
                return copy.deepcopy(self._records[seq - 1])
            return None

    def query(
        self,
        *,
        trace_key: str | None = None,
        actor: str | None = None,
        action: str | None = None,
        action_prefix: str | None = None,
        limit: int | None = None,
    ) -> list[AuditRecord]:
        with self._lock:
            out = []
            for r in self._records:
                if trace_key is not None and r.trace_key != trace_key:
                    continue
                if actor is not None and r.actor != actor:
                    continue
                if action is not None and r.action != action:
                    continue
                if action_prefix is not None and not r.action.startswith(action_prefix):
                    continue
                out.append(copy.deepcopy(r))
                if limit is not None and len(out) >= limit:
                    break
            return out

    def actions(self) -> list[str]:
        with self._lock:
            return [r.action for r in self._records]

    def verify_integrity(self) -> bool:
        """重算哈希链，任何篡改/删除都会导致校验失败。"""
        with self._lock:
            prev = _GENESIS
            for i, r in enumerate(self._records, start=1):
                if r.seq != i or r.prev_hash != prev:
                    return False
                body = {
                    "seq": r.seq,
                    "actor": r.actor,
                    "action": r.action,
                    "trace_key": r.trace_key,
                    "evidence_id": r.evidence_id,
                    "contract_version": r.contract_version,
                    "executed_at_ms": r.executed_at_ms,
                    "recorded_at_ms": r.recorded_at_ms,
                    "detail": r.detail,
                }
                if self._hash_of(body, prev) != r.record_hash:
                    return False
                prev = r.record_hash
            return True

    # 刻意不提供 update / delete / clear 接口：审计流不允许丢弃
