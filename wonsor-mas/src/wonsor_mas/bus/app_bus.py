"""应用总线（表 6-1）：请求—确认模型；写通道串行化，按 seam_id 排队，不合并写入；500ms 超时即失败。"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.errors import BusUnavailableError, WriteTimeoutError

WRITE_TIMEOUT_MS = 500.0


@dataclass
class WriteOutcome:
    ok: bool
    applied: dict[str, float]
    readback: dict[str, float]
    readback_ok: bool
    readback_status_code: str  # OK / MISMATCH / UNSUPPORTED / TIMEOUT
    latency_ms: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "applied": dict(self.applied),
            "readback": dict(self.readback),
            "readback_ok": self.readback_ok,
            "readback_status_code": self.readback_status_code,
            "latency_ms": self.latency_ms,
            "detail": dict(self.detail),
        }


class AppBus:
    """请求—确认式写通道。写动作 forever 串行（互斥锁），后到者等待，不合并写入。"""

    def __init__(self, clock, write_timeout_ms: float = WRITE_TIMEOUT_MS):
        self.clock = clock
        self.write_timeout_ms = write_timeout_ms
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._idem_cache: dict[str, WriteOutcome] = {}
        self._offline = False
        self.write_log: list[dict[str, Any]] = []
        self._active_writers = 0
        self.max_concurrent_writers = 0

    def set_offline(self, offline: bool = True) -> None:
        with self._state_lock:
            self._offline = bool(offline)

    @property
    def offline(self) -> bool:
        with self._state_lock:
            return self._offline

    def execute_write(
        self,
        seam_id: str,
        idempotency_key: str,
        perform: Callable[[], WriteOutcome],
    ) -> WriteOutcome:
        if self.offline:
            raise BusUnavailableError("应用总线离线，写通道不可用")
        # 写通道串行化：同一时刻只允许一个写入；后到者等待；绝不合并写入
        with self._write_lock:
            if idempotency_key in self._idem_cache:
                cached = copy.deepcopy(self._idem_cache[idempotency_key])
                cached.detail["idempotent_replay"] = True
                return cached
            with self._state_lock:
                self._active_writers += 1
                self.max_concurrent_writers = max(self.max_concurrent_writers, self._active_writers)
            start = self.clock.now_ms()
            try:
                outcome = perform()
                sim_latency = max(0.0, float(outcome.latency_ms))
                if sim_latency > 0:
                    self.clock.advance(sim_latency)
                end = self.clock.now_ms()
                if sim_latency > self.write_timeout_ms or outcome.readback_status_code == "TIMEOUT":
                    self.write_log.append({
                        "seam_id": seam_id,
                        "idempotency_key": idempotency_key,
                        "start_ms": start,
                        "end_ms": end,
                        "outcome": "TIMEOUT",
                    })
                    raise WriteTimeoutError(
                        f"写超时 {sim_latency:.1f}ms > {self.write_timeout_ms}ms: seam={seam_id}"
                    )
                self.write_log.append({
                    "seam_id": seam_id,
                    "idempotency_key": idempotency_key,
                    "start_ms": start,
                    "end_ms": end,
                    "outcome": "OK" if outcome.readback_ok else "READBACK_FAIL",
                    "latency_ms": sim_latency,
                })
                if outcome.readback_status_code == "OK":
                    self._idem_cache[idempotency_key] = copy.deepcopy(outcome)
                return outcome
            finally:
                with self._state_lock:
                    self._active_writers -= 1

    def overlaps_detected(self) -> bool:
        """写日志中是否存在时间窗重叠（应为 False）。"""
        logs = sorted(self.write_log, key=lambda x: x["start_ms"])
        for prev, cur in zip(logs, logs[1:]):
            if cur["start_ms"] < prev["end_ms"]:
                return True
        return False

    def snapshot_stats(self) -> dict[str, Any]:
        return {
            "writes": len(self.write_log),
            "max_concurrent_writers": self.max_concurrent_writers,
            "overlaps_detected": self.overlaps_detected(),
            "timeout_ms": self.write_timeout_ms,
        }
