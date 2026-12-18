"""共享记忆基类：只追加不改写 + 单一写者强制。

- 每类共享资产只有一个（或按字段唯一指定的）写入者，其余子智能体只读；
- 只追加不改写：纠错必须追加一条带理由与证据链的纠正记录；
- 线程安全：并发写入下无覆盖写；
- 记录一经写入不可变，读取返回深拷贝，防止外部篡改。
"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..core.errors import (
    DuplicateRecordError,
    InvalidConclusionError,
    SingleWriterViolation,
)
from ..core.ids import new_record_id


@dataclass(frozen=True)
class StoreRecord:
    seq: int
    record_id: str
    key: str
    kind: str
    writer: str
    data: dict[str, Any]
    created_at_ms: float
    evidence_id: str | None = None
    contract_version: str | None = None
    executed_at_ms: float | None = None
    trace_key: str | None = None
    correction_of: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "record_id": self.record_id,
            "key": self.key,
            "kind": self.kind,
            "writer": self.writer,
            "data": copy.deepcopy(self.data),
            "created_at_ms": self.created_at_ms,
            "evidence_id": self.evidence_id,
            "contract_version": self.contract_version,
            "executed_at_ms": self.executed_at_ms,
            "trace_key": self.trace_key,
            "correction_of": self.correction_of,
            "reason": self.reason,
        }


class AppendOnlyStore:
    """追加写的共享资产存储。不提供 update/delete 接口。"""

    def __init__(
        self,
        name: str,
        writers: Iterable[str],
        *,
        kind_writers: dict[str, str] | None = None,
        retention: str = "",
        description: str = "",
    ):
        self.name = name
        self.writers = frozenset(writers)
        self.kind_writers = dict(kind_writers or {})
        self.retention = retention
        self.description = description
        self._records: list[StoreRecord] = []
        self._seq = 0
        self._lock = threading.RLock()

    # -- 写者校验 ----------------------------------------------------------
    def writer_for_kind(self, kind: str) -> str | None:
        if kind in self.kind_writers:
            return self.kind_writers[kind]
        base = kind[:-len(".correction")] if kind.endswith(".correction") else kind
        if base in self.kind_writers:
            return self.kind_writers[base]
        return None

    def _authorize(self, writer: str, kind: str) -> None:
        required = self.writer_for_kind(kind)
        if required is not None:
            if writer != required:
                raise SingleWriterViolation(
                    f"{self.name}: 写者 {writer} 无权写入 {kind}（唯一写者: {required}）"
                )
        elif writer not in self.writers:
            raise SingleWriterViolation(
                f"{self.name}: 写者 {writer} 非授权写者（授权: {sorted(self.writers)}）"
            )

    # -- 追加 --------------------------------------------------------------
    def _append(
        self,
        *,
        key: str,
        kind: str,
        writer: str,
        data: dict[str, Any],
        created_at_ms: float = 0.0,
        evidence_id: str | None = None,
        contract_version: str | None = None,
        executed_at_ms: float | None = None,
        trace_key: str | None = None,
        correction_of: str | None = None,
        reason: str | None = None,
    ) -> StoreRecord:
        self._authorize(writer, kind)
        with self._lock:
            self._seq += 1
            record = StoreRecord(
                seq=self._seq,
                record_id=new_record_id("REC"),
                key=key,
                kind=kind,
                writer=writer,
                data=copy.deepcopy(dict(data)),
                created_at_ms=float(created_at_ms),
                evidence_id=evidence_id,
                contract_version=contract_version,
                executed_at_ms=executed_at_ms,
                trace_key=trace_key,
                correction_of=correction_of,
                reason=reason,
            )
            self._records.append(record)
            return record

    # -- 读 ----------------------------------------------------------------
    def count(self) -> int:
        with self._lock:
            return len(self._records)

    def records(self) -> list[StoreRecord]:
        with self._lock:
            return [copy.deepcopy(r) for r in self._records]

    def raw_records(self) -> list[StoreRecord]:
        """内部/测试用只读视图（返回原记录引用列表副本，数据仍应视为只读）。"""
        with self._lock:
            return list(self._records)

    def by_key(self, key: str) -> list[StoreRecord]:
        with self._lock:
            return [copy.deepcopy(r) for r in self._records if r.key == key]

    def get_record(self, record_id: str) -> StoreRecord | None:
        with self._lock:
            for r in self._records:
                if r.record_id == record_id:
                    return copy.deepcopy(r)
        return None

    def keys(self) -> list[str]:
        with self._lock:
            seen: dict[str, None] = {}
            for r in self._records:
                seen.setdefault(r.key, None)
            return list(seen.keys())

    def count_by_writer(self) -> dict[str, int]:
        with self._lock:
            out: dict[str, int] = {}
            for r in self._records:
                out[r.writer] = out.get(r.writer, 0) + 1
            return out

    # -- 追加纠正（不覆盖原记录） --------------------------------------------
    def append_correction(
        self,
        writer: str,
        target_record_id: str,
        corrected_fields: dict[str, Any],
        reason: str,
        *,
        created_at_ms: float = 0.0,
        evidence_id: str | None = None,
        contract_version: str | None = None,
        executed_at_ms: float | None = None,
        trace_key: str | None = None,
    ) -> StoreRecord:
        if not reason or not reason.strip():
            raise ValueError("纠正记录必须写明理由")
        with self._lock:
            target = None
            for r in self._records:
                if r.record_id == target_record_id:
                    target = r
                    break
        if target is None:
            raise KeyError(f"目标记录不存在: {target_record_id}")
        if target.correction_of is not None:
            raise ValueError("不允许对纠正记录再次追加纠正，请纠正原始记录")
        return self._append(
            key=target.key,
            kind=f"{target.kind}.correction",
            writer=writer,
            data={
                "corrected_fields": copy.deepcopy(dict(corrected_fields)),
                "reason": reason,
                "target_record_id": target_record_id,
                "target_kind": target.kind,
            },
            created_at_ms=created_at_ms,
            evidence_id=evidence_id,
            contract_version=contract_version,
            executed_at_ms=executed_at_ms,
            trace_key=trace_key,
            correction_of=target_record_id,
            reason=reason,
        )

    def corrections_for(self, target_record_id: str) -> list[StoreRecord]:
        with self._lock:
            return [
                copy.deepcopy(r) for r in self._records
                if r.correction_of == target_record_id
            ]


__all__ = [
    "StoreRecord", "AppendOnlyStore", "SingleWriterViolation",
    "DuplicateRecordError", "InvalidConclusionError",
]
