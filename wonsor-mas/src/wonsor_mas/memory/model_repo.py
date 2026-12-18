"""模型与策略仓库（共享资产 5）：主键 版本号；写者 SA-05；读者 SA-02/04/08；保留最近 5 版。

版本同版本绑定：模型权重/阈值/特征工程/响应面快照/策略同版本号，禁止混搭。
职责分离：
- SA-05 发布（publish）模型版本（唯一写者），新版本初始为 shadow；
- SA-08 拥有版本生命周期决定权（activate / rollback / mark_gray / retire），属 L4 版本决定。
- 回滚优先于任何在线优化任务：通过 request_rollback / pending_rollback 暴露给编排器。
"""
from __future__ import annotations

import copy
import threading
from typing import Any

from ..core.errors import DuplicateRecordError, NoActiveModelError, SingleWriterViolation

MAX_RETAINED_VERSIONS = 5


class ModelRepository:
    def __init__(self, clock=None):
        self.clock = clock
        self._bundles: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self._events: list[dict[str, Any]] = []
        self._pending_rollback: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self.on_rollback: Any = None

    # -- 内部事件 ----------------------------------------------------------
    def _event(self, action: str, version: str, writer: str, reason: str = "") -> None:
        self._events.append({
            "action": action,
            "version": version,
            "writer": writer,
            "reason": reason,
            "at_ms": self.clock.now_ms() if self.clock else None,
        })

    def _require_writer(self, writer: str, allowed: str, action: str) -> None:
        if writer != allowed:
            raise SingleWriterViolation(
                f"model_repo: {action} 只能由 {allowed} 执行（写者={writer}）"
            )

    def _enforce_retention(self) -> None:
        """保留最近 5 版：超出时淘汰最旧的非现役版本（不物理删除，标记 evicted）。"""
        while True:
            retained = [v for v in self._order if self._bundles[v]["status"] != "evicted"]
            if len(retained) <= MAX_RETAINED_VERSIONS:
                return
            victim = next(
                (v for v in retained if self._bundles[v]["status"] != "active"), None
            )
            if victim is None:
                return
            self._bundles[victim]["status"] = "evicted"
            self._event("evict", victim, "SYSTEM", f"retention_keep_latest_{MAX_RETAINED_VERSIONS}")

    # -- SA-05：发布 -------------------------------------------------------
    def publish(self, bundle: dict[str, Any], *, writer: str = "SA-05") -> dict[str, Any]:
        self._require_writer(writer, "SA-05", "publish")
        version = str(bundle.get("version", "")).strip()
        if not version:
            raise ValueError("模型版本必须带 version")
        with self._lock:
            if version in self._bundles:
                raise DuplicateRecordError(f"模型版本 {version} 已存在，禁止覆盖")
            stored = copy.deepcopy(bundle)
            stored["status"] = "shadow"
            stored["published_by"] = writer
            stored["published_at_ms"] = self.clock.now_ms() if self.clock else 0.0
            self._bundles[version] = stored
            self._order.append(version)
            self._event("publish", version, writer)
            self._enforce_retention()
            return copy.deepcopy(stored)

    # -- SA-08：版本生命周期决定 -------------------------------------------
    def activate(self, version: str, *, writer: str = "SA-08", reason: str = "") -> None:
        self._require_writer(writer, "SA-08", "activate")
        with self._lock:
            if version not in self._bundles:
                raise KeyError(f"模型版本不存在: {version}")
            if self._bundles[version]["status"] == "evicted":
                raise ValueError(f"模型版本已淘汰: {version}")
            for v, b in self._bundles.items():
                if v != version and b["status"] == "active":
                    b["status"] = "retired"
            self._bundles[version]["status"] = "active"
            self._bundles[version]["activated_at_ms"] = self.clock.now_ms() if self.clock else 0.0
            self._event("activate", version, writer, reason)

    def mark_gray(self, version: str, *, writer: str = "SA-08", reason: str = "") -> None:
        self._require_writer(writer, "SA-08", "mark_gray")
        with self._lock:
            if version not in self._bundles:
                raise KeyError(f"模型版本不存在: {version}")
            self._bundles[version]["gray"] = True
            self._bundles[version]["gray_started_at_ms"] = self.clock.now_ms() if self.clock else 0.0
            self._event("gray", version, writer, reason)

    def retire(self, version: str, *, writer: str = "SA-08", reason: str = "") -> None:
        self._require_writer(writer, "SA-08", "retire")
        with self._lock:
            if version not in self._bundles:
                raise KeyError(f"模型版本不存在: {version}")
            if self._bundles[version]["status"] != "active":
                self._bundles[version]["status"] = "retired"
            self._event("retire", version, writer, reason)

    def rollback(self, to_version: str, *, writer: str = "SA-08", reason: str = "") -> None:
        self._require_writer(writer, "SA-08", "rollback")
        with self._lock:
            if to_version not in self._bundles:
                raise KeyError(f"回滚目标版本不存在: {to_version}")
            if self._bundles[to_version]["status"] == "evicted":
                raise ValueError(f"回滚目标版本已淘汰: {to_version}")
            for v, b in self._bundles.items():
                if b["status"] == "active" and v != to_version:
                    b["status"] = "rolled_back"
            self._bundles[to_version]["status"] = "active"
            self._bundles[to_version]["activated_at_ms"] = self.clock.now_ms() if self.clock else 0.0
            self._event("rollback", to_version, writer, reason)
            cb = self.on_rollback
            if cb is not None:
                try:
                    cb(copy.deepcopy(self._bundles[to_version]))
                except Exception:  # noqa: BLE001 - 联动回滚失败不影响模型回滚本身
                    pass

    # -- 回滚优先级 --------------------------------------------------------
    def request_rollback(self, target_version: str, reason: str, *, writer: str = "SA-08") -> dict[str, Any]:
        self._require_writer(writer, "SA-08", "request_rollback")
        with self._lock:
            if target_version not in self._bundles:
                raise KeyError(f"回滚目标版本不存在: {target_version}")
            self._pending_rollback = {"target_version": target_version, "reason": reason}
            self._event("request_rollback", target_version, writer, reason)
            return dict(self._pending_rollback)

    @property
    def pending_rollback(self) -> dict[str, Any] | None:
        with self._lock:
            return None if self._pending_rollback is None else dict(self._pending_rollback)

    def complete_pending_rollback(self, *, writer: str = "SA-08") -> str | None:
        with self._lock:
            if self._pending_rollback is None:
                return None
            target = self._pending_rollback["target_version"]
            reason = self._pending_rollback["reason"]
        self.rollback(target, writer=writer, reason=reason)
        with self._lock:
            self._pending_rollback = None
        return target

    # -- 查询 --------------------------------------------------------------
    def active_bundle(self) -> dict[str, Any]:
        with self._lock:
            for v in reversed(self._order):
                if self._bundles[v]["status"] == "active":
                    return copy.deepcopy(self._bundles[v])
        raise NoActiveModelError("模型仓库没有现役版本")

    def active_version(self) -> str:
        return self.active_bundle()["version"]

    def get(self, version: str) -> dict[str, Any]:
        with self._lock:
            if version not in self._bundles:
                raise KeyError(f"模型版本不存在: {version}")
            return copy.deepcopy(self._bundles[version])

    def status(self, version: str) -> str:
        return self.get(version)["status"]

    def all_versions(self) -> list[str]:
        with self._lock:
            return list(self._order)

    def retained_versions(self) -> list[str]:
        with self._lock:
            return [v for v in self._order if self._bundles[v]["status"] != "evicted"]

    def previous_retained_version(self) -> str | None:
        """返回可用于回滚的上一现役（retired/rolled_back）版本。"""
        with self._lock:
            active = None
            for v in reversed(self._order):
                if self._bundles[v]["status"] == "active":
                    active = v
                    break
            if active is None:
                return None
            idx = self._order.index(active)
            for v in reversed(self._order[:idx]):
                if self._bundles[v]["status"] in ("retired", "rolled_back", "shadow"):
                    return v
        return None

    def history(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._events)
