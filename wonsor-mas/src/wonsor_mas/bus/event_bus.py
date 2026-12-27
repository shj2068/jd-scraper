"""事件总线（表 6-1）：至少一次投递、幂等键去重、P95 ≤200 ms、离线本地缓冲。

- 消息由生产者发布到 topic，由订阅者（编排器）消费；
- 每个订阅者按 (subscriber_id, 幂等键) 去重，保证 at-least-once 下语义幂等；
- 投递失败自动重入队（至多 max_attempts 次），耗尽后进入死信；
- 总线离线时发布进入本地缓冲（边缘缓存 ≥72h），恢复后重投；
- 记录投递时延用于 SLO 统计。
"""
from __future__ import annotations

import copy
import statistics
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable


def _key_of(event: Any) -> str | None:
    if isinstance(event, dict):
        return event.get("idempotency_key") or event.get("event_id")
    return getattr(event, "idempotency_key", None) or getattr(event, "event_id", None)


@dataclass
class _Subscriber:
    subscriber_id: str
    handler: Callable[[Any], None]
    seen: set[str]
    delivered: int = 0
    duplicates: int = 0


class EventBus:
    def __init__(self, clock, *, max_attempts: int = 3, buffer_hours: int = 72):
        self.clock = clock
        self.max_attempts = max_attempts
        self.buffer_hours = buffer_hours
        self._queue: deque[dict[str, Any]] = deque()
        self._subscribers: dict[str, list[_Subscriber]] = {}
        self._offline = False
        self._lock = threading.RLock()
        self._dispatch_lock = threading.Lock()
        self.stats = {
            "published": 0,
            "delivered": 0,
            "duplicates_skipped": 0,
            "handler_errors": 0,
            "offline_published": 0,
            "dead_letters": 0,
        }
        self.latencies_ms: list[float] = []
        self.dead_letters: list[dict[str, Any]] = []

    # -- 订阅 --------------------------------------------------------------
    def subscribe(self, topic: str, handler: Callable[[Any], None], subscriber_id: str | None = None) -> str:
        with self._lock:
            sid = subscriber_id or f"sub-{len(self._subscribers)}-{len(self._subscribers.get(topic, []))}"
            self._subscribers.setdefault(topic, []).append(_Subscriber(sid, handler, set()))
            return sid

    # -- 状态 --------------------------------------------------------------
    def set_offline(self, offline: bool = True) -> None:
        with self._lock:
            self._offline = bool(offline)

    @property
    def offline(self) -> bool:
        with self._lock:
            return self._offline

    def pending_count(self) -> int:
        with self._lock:
            return len(self._queue)

    def pending_events(self) -> list[Any]:
        with self._lock:
            return [copy.deepcopy(q["event"]) for q in self._queue]

    # -- 发布 / 投递 -------------------------------------------------------
    def publish(self, topic: str, event: Any) -> None:
        with self._lock:
            self.stats["published"] += 1
            if self._offline:
                self.stats["offline_published"] += 1
            self._queue.append({
                "topic": topic,
                "event": event,
                "published_at_ms": self.clock.now_ms(),
                "attempts": 0,
            })

    def drain(self, *, limit: int = 100_000) -> int:
        """把队列中的事件投递给订阅者；总线离线时直接返回 0（事件保留在队列）。"""
        with self._lock:
            if self._offline:
                return 0
        delivered = 0
        with self._dispatch_lock:
            iterations = 0
            while iterations < limit:
                iterations += 1
                with self._lock:
                    if self._offline or not self._queue:
                        break
                    item = self._queue.popleft()
                topic = item["topic"]
                event = item["event"]
                key = _key_of(event)
                with self._lock:
                    subs = list(self._subscribers.get(topic, []))
                if not subs:
                    continue
                for sub in subs:
                    if key is not None and key in sub.seen:
                        with self._lock:
                            sub.duplicates += 1
                            self.stats["duplicates_skipped"] += 1
                        continue
                    try:
                        sub.handler(event)
                    except Exception as exc:  # noqa: BLE001
                        with self._lock:
                            self.stats["handler_errors"] += 1
                        item["attempts"] += 1
                        if item["attempts"] < self.max_attempts:
                            with self._lock:
                                self._queue.append(item)
                        else:
                            with self._lock:
                                self.stats["dead_letters"] += 1
                                self.dead_letters.append({
                                    "topic": topic,
                                    "event_id": _key_of(event),
                                    "error": f"{type(exc).__name__}: {exc}",
                                })
                        break
                    else:
                        if key is not None:
                            sub.seen.add(key)
                        sub.delivered += 1
                        delivered += 1
                        with self._lock:
                            self.stats["delivered"] += 1
                            latency = self.clock.now_ms() - item["published_at_ms"]
                            if latency >= 0:
                                self.latencies_ms.append(latency)
        return delivered

    # -- SLO 统计 ----------------------------------------------------------
    def latency_p95_ms(self) -> float:
        with self._lock:
            if not self.latencies_ms:
                return 0.0
            data = sorted(self.latencies_ms)
            idx = min(len(data) - 1, int(round(0.95 * (len(data) - 1))))
            return data[idx]

    def latency_max_ms(self) -> float:
        with self._lock:
            return max(self.latencies_ms) if self.latencies_ms else 0.0

    def snapshot_stats(self) -> dict[str, Any]:
        with self._lock:
            out = dict(self.stats)
            out["pending"] = len(self._queue)
            out["latency_p95_ms"] = self.latency_p95_ms()
            out["latency_max_ms"] = self.latency_max_ms()
            return out
