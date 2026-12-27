"""时统与心跳（表 4-2 总则 / 权限随节拍）。

心跳是安全输入：任一子智能体或传感通道连续 3 次心跳缺失即判失联 → SA-07 冻结写入。
跨通道偏差 ≤1ms 的判定由 SA-01 在时间同步时执行。
"""
from __future__ import annotations

import threading

MISS_THRESHOLD = 3
PTP_ALIGNMENT_LIMIT_MS = 1.0


class HeartbeatMonitor:
    def __init__(self, clock=None, miss_threshold: int = MISS_THRESHOLD):
        self.clock = clock
        self.miss_threshold = miss_threshold
        self._beat: dict[str, int] = {}
        self._missed: dict[str, int] = {}
        self._last_beat_ms: dict[str, float] = {}
        self._lost: set[str] = set()
        self._lock = threading.RLock()

    def register(self, channel_id: str) -> None:
        with self._lock:
            self._beat.setdefault(channel_id, 0)
            self._missed.setdefault(channel_id, 0)
            self._last_beat_ms.setdefault(channel_id, -1.0)

    def beat(self, channel_id: str, at_ms: float | None = None) -> None:
        with self._lock:
            self._beat[channel_id] = self._beat.get(channel_id, 0) + 1
            self._missed[channel_id] = 0
            self._last_beat_ms[channel_id] = self.clock.now_ms() if at_ms is None and self.clock else (
                at_ms if at_ms is not None else 0.0
            )
            self._lost.discard(channel_id)

    def mark_missing(self, channel_id: str, consecutive: int = 1) -> bool:
        """记录连续缺失心跳次数；达到阈值即判失联并返回 True。"""
        with self._lock:
            missed = self._missed.get(channel_id, 0) + consecutive
            self._missed[channel_id] = missed
            lost = missed >= self.miss_threshold
            if lost:
                self._lost.add(channel_id)
            return lost

    def missed_count(self, channel_id: str) -> int:
        with self._lock:
            return self._missed.get(channel_id, 0)

    def beat_count(self, channel_id: str) -> int:
        with self._lock:
            return self._beat.get(channel_id, 0)

    def is_lost(self, channel_id: str) -> bool:
        with self._lock:
            return channel_id in self._lost

    def lost_channels(self) -> list[str]:
        with self._lock:
            return sorted(self._lost)

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            ids = sorted(set(self._beat) | set(self._missed))
            return {
                cid: {
                    "beats": self._beat.get(cid, 0),
                    "missed": self._missed.get(cid, 0),
                    "last_beat_ms": self._last_beat_ms.get(cid, -1.0),
                    "lost": cid in self._lost,
                }
                for cid in ids
            }
