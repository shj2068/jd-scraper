"""全通道对齐的虚拟时钟。

测试环境使用可推进的虚拟时钟（毫秒），保证时延预算、令牌有效期、心跳
判断与审计时刻全部确定性可复现。生产环境替换为 PTP 对时后的系统时钟。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

EPOCH = datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start_ms: float = 0.0):
        self._t = float(start_ms)
        self._lock = threading.Lock()

    def now_ms(self) -> float:
        with self._lock:
            return self._t

    def advance(self, ms: float) -> float:
        if ms < 0:
            raise ValueError("时钟不可倒退")
        with self._lock:
            self._t += float(ms)
            return self._t

    def iso(self, at_ms: float | None = None) -> str:
        t = self._t if at_ms is None else float(at_ms)
        return (EPOCH + timedelta(milliseconds=t)).isoformat()

    def timestamp(self, at_ms: float | None = None) -> str:
        return self.iso(at_ms)
