"""试验库（共享资产 2）：主键 seam_id + 参数序号；唯一写者 SA-04；读者 SA-05/08；保留 ≥5 年。

- 四元标签必填：材料、板厚、接头形式、设备状态；缺任一标签的样本挂起、不入库；
- 只追加不改写，纠错靠追加纠正记录；
- 长期未回标样本降权；
- 响应面/标定关系带失效期，换批、大修、换光学件即作废（由 SurfaceValidity 管理）。
"""
from __future__ import annotations

import copy
import math
import threading
from dataclasses import dataclass
from typing import Any

from ..core.errors import DuplicateRecordError, LabelMissingError, SingleWriterViolation
from .base import AppendOnlyStore, StoreRecord

FOUR_TAG_KEYS = ("material", "thickness_mm", "joint_type", "equipment_state")


@dataclass(frozen=True)
class ParameterCoverage:
    context: dict[str, Any]
    count: int
    ranges: dict[str, tuple[float, float]]

    def covers(self, params: dict[str, float]) -> bool:
        if self.count <= 0:
            return False
        for dim, value in params.items():
            if dim not in self.ranges:
                return False
            lo, hi = self.ranges[dim]
            if value < lo - 1e-9 or value > hi + 1e-9:
                return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "context": dict(self.context),
            "count": self.count,
            "ranges": {k: [lo, hi] for k, (lo, hi) in self.ranges.items()},
        }


class SurfaceValidity:
    """响应面/标定关系的时效管理：换批、大修、换光学件即作废。"""

    def __init__(self, clock=None):
        self.clock = clock
        self.invalid = False
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def invalidate(self, reason: str) -> None:
        with self._lock:
            self.invalid = True
            self.events.append({
                "action": "invalidate",
                "reason": reason,
                "at_ms": self.clock.now_ms() if self.clock else None,
            })

    def reset(self, reason: str = "recalibrated") -> None:
        with self._lock:
            self.invalid = False
            self.events.append({
                "action": "reset",
                "reason": reason,
                "at_ms": self.clock.now_ms() if self.clock else None,
            })


class ExperimentLibrary(AppendOnlyStore):
    def __init__(self):
        super().__init__(
            "experiment_library",
            writers=("SA-04",),
            kind_writers={"sample": "SA-04"},
            retention="≥5年",
            description="试验库：参数—结果样本对（四元标签必填，只追加不改写）",
        )
        self.pending: list[dict[str, Any]] = []
        self._pending_lock = threading.Lock()

    # -- 写入（SA-04） -----------------------------------------------------
    def submit(
        self,
        *,
        writer: str = "SA-04",
        seam_id: str,
        param_seq: int,
        params: dict[str, float],
        result: dict[str, Any],
        four_tags: dict[str, Any],
        evidence_id: str,
        contract_version: str = "internal.experiment/1.0",
        executed_at_ms: float,
        created_at_ms: float | None = None,
        trace_key: str | None = None,
        source: str = "production",
    ) -> StoreRecord:
        if writer != "SA-04":
            raise SingleWriterViolation(
                f"experiment_library: 写者 {writer} 无权写入样本（唯一写者: SA-04）"
            )
        if not evidence_id or executed_at_ms is None:
            raise LabelMissingError("样本缺少证据编号或执行时刻，不予入库")
        missing = [
            k for k in FOUR_TAG_KEYS
            if k not in four_tags or four_tags[k] in (None, "", [])
        ]
        key = f"{seam_id}:{param_seq}"
        if missing:
            with self._pending_lock:
                self.pending.append({
                    "key": key,
                    "seam_id": seam_id,
                    "param_seq": param_seq,
                    "params": copy.deepcopy(params),
                    "result": copy.deepcopy(result),
                    "four_tags": copy.deepcopy(four_tags),
                    "missing_tags": missing,
                    "writer": writer,
                    "created_at_ms": float(created_at_ms if created_at_ms is not None else executed_at_ms),
                })
            raise LabelMissingError(
                f"样本 {key} 缺四元标签 {missing}，挂起不入库（不参与训练）"
            )
        with self._lock:
            for r in self._records:
                if r.kind == "sample" and r.key == key:
                    raise DuplicateRecordError(
                        f"试验库主键重复 {key}：只追加不改写，请追加纠正记录"
                    )
        return self._append(
            key=key,
            kind="sample",
            writer=writer,
            data={
                "seam_id": seam_id,
                "param_seq": param_seq,
                "params": copy.deepcopy(params),
                "result": copy.deepcopy(result),
                "four_tags": copy.deepcopy(four_tags),
                "source": source,
            },
            created_at_ms=float(created_at_ms if created_at_ms is not None else executed_at_ms),
            evidence_id=evidence_id,
            contract_version=contract_version,
            executed_at_ms=executed_at_ms,
            trace_key=trace_key,
        )

    # -- 读 ----------------------------------------------------------------
    def _tags_match(self, tags: dict[str, Any], four_tags: dict[str, Any]) -> bool:
        for k in FOUR_TAG_KEYS:
            a, b = tags.get(k), four_tags.get(k)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                if abs(float(a) - float(b)) > 1e-9:
                    return False
            elif a != b:
                return False
        return True

    def samples(self) -> list[dict[str, Any]]:
        records = self.raw_records()
        by_id: dict[str, dict[str, Any]] = {}
        out: list[dict[str, Any]] = []
        for r in records:
            if r.kind == "sample":
                d = {
                    "record_id": r.record_id,
                    "seq": r.seq,
                    "key": r.key,
                    "writer": r.writer,
                    "evidence_id": r.evidence_id,
                    "contract_version": r.contract_version,
                    "executed_at_ms": r.executed_at_ms,
                    "created_at_ms": r.created_at_ms,
                    "corrections": [],
                    **copy.deepcopy(r.data),
                }
                by_id[r.record_id] = d
                out.append(d)
            elif r.kind == "sample.correction":
                target = by_id.get(r.correction_of or "")
                if target is None:
                    continue
                corrected = r.data.get("corrected_fields", {})
                for k, v in corrected.items():
                    if k in ("params", "result", "four_tags") and isinstance(v, dict):
                        target.setdefault(k, {})
                        target[k].update(copy.deepcopy(v))
                    else:
                        target[k] = copy.deepcopy(v)
                target["corrections"].append({
                    "record_id": r.record_id,
                    "corrected_fields": copy.deepcopy(corrected),
                    "reason": r.reason,
                    "writer": r.writer,
                })
        return [copy.deepcopy(d) for d in out]

    def sample_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._records if r.kind == "sample")

    def pending_count(self) -> int:
        with self._pending_lock:
            return len(self.pending)

    def samples_for(self, four_tags: dict[str, Any]) -> list[dict[str, Any]]:
        return [s for s in self.samples() if self._tags_match(s.get("four_tags", {}), four_tags)]

    def coverage(self, four_tags: dict[str, Any]) -> ParameterCoverage:
        matched = [
            s for s in self.samples()
            if self._tags_match(s.get("four_tags", {}), four_tags)
        ]
        ranges: dict[str, tuple[float, float]] = {}
        for s in matched:
            for dim, value in s.get("params", {}).items():
                v = float(value)
                if dim not in ranges:
                    ranges[dim] = (v, v)
                else:
                    lo, hi = ranges[dim]
                    ranges[dim] = (min(lo, v), max(hi, v))
        return ParameterCoverage(
            context={k: four_tags.get(k) for k in FOUR_TAG_KEYS},
            count=len(matched),
            ranges=ranges,
        )

    def decayed_weights(self, now_ms: float, half_life_days: float = 30.0) -> dict[str, float]:
        """长期未回标样本降权（指数衰减，下限 0.1）；已回标样本权重保持 1.0。"""
        out: dict[str, float] = {}
        for s in self.samples():
            result = s.get("result", {})
            backfilled = bool(result.get("backfilled")) or result.get("metallography_measured_mm") is not None
            if backfilled:
                out[s["key"]] = 1.0
                continue
            age_days = max(0.0, (now_ms - float(s.get("created_at_ms", now_ms))) / 86_400_000.0)
            weight = math.exp(-math.log(2) * age_days / half_life_days)
            out[s["key"]] = max(0.1, round(weight, 4))
        return out
