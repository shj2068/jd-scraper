"""提示词/策略版本注册表（独立于模型仓库）。

单一写者与生命周期分离：
- 版本发布（影子版本）= SA-05（离线/影子，红线一）；
- 灰度/转正/退役/回滚 = SA-08；
- 保留最近 5 版，现役与上一现役版本不会被淘汰；
- 支持按集合版本（PSET/PLSET）做模型 bundle 联动回滚。

在线子智能体只通过 PromptRegistry / PolicyRegistry 读取当前现役版本。
"""
from __future__ import annotations

import copy
import re
import threading
from typing import Any

from ..core.errors import SingleWriterViolation
from ..governance.redlines import assert_offline_evolution
from .schema import (
    POLICY_SLOT_IDS,
    PROMPT_SLOT_IDS,
    SLOT_IDS,
    SLOT_SPECS,
    RenderedPrompt,
    SlotSpec,
    canonical_hash,
)

WRITER_PUBLISH = "SA-05"
WRITER_LIFECYCLE = "SA-08"
DEFAULT_RETAIN_VERSIONS = 5


class EvolutionRegistry:
    def __init__(self, clock=None, store=None, retain: int = DEFAULT_RETAIN_VERSIONS):
        self.clock = clock
        self.store = store
        self.retain = int(retain)
        self._lock = threading.RLock()
        self._records: dict[str, dict] = {}
        self._slot_order: dict[str, list[str]] = {}
        self._previous_active: dict[str, str] = {}
        self._slot_seq: dict[str, int] = {}
        self._prompt_set_history: dict[str, dict] = {}
        self._policy_set_history: dict[str, dict] = {}
        self._register_baseline()

    # ------------------------------------------------------------------ 初始化/基础
    def _now(self) -> float:
        return self.clock.now_ms() if self.clock is not None else 0.0

    def _emit(self, event_type: str, payload: dict) -> None:
        if self.store is not None:
            self.store.append_event(event_type, payload, at_ms=self._now())

    def _register_baseline(self) -> None:
        for spec in SLOT_SPECS.values():
            vid = spec.baseline_version_id
            rec = {
                "version_id": vid,
                "slot_id": spec.slot_id,
                "kind": spec.kind,
                "agent": spec.agent,
                "name": spec.name,
                "risk_class": spec.risk_class,
                "content": copy.deepcopy(spec.default_content),
                "content_hash": canonical_hash(spec.default_content),
                "parent_version": None,
                "status": "active",
                "gray": False,
                "author": WRITER_PUBLISH,
                "created_at_ms": 0.0,
                "applied_at_ms": 0.0,
                "candidate_id": "",
                "evidence": [],
                "note": "baseline",
                "lifecycle_note": "",
                "approval": None,
            }
            self._records[vid] = rec
            self._slot_order[spec.slot_id] = [vid]
            self._slot_seq[spec.slot_id] = 1
        self._register_current_sets()

    def slot(self, slot_id: str) -> SlotSpec:
        try:
            return SLOT_SPECS[slot_id]
        except KeyError as exc:
            raise KeyError(f"未知进化槽位: {slot_id}") from exc

    def has_slot(self, slot_id: str) -> bool:
        return slot_id in SLOT_SPECS

    def slot_ids(self) -> list[str]:
        return list(SLOT_IDS)

    @staticmethod
    def _require_publish(writer: str, kind: str) -> None:
        if writer != WRITER_PUBLISH:
            raise SingleWriterViolation(
                f"进化版本发布只能由 SA-05 执行（写者={writer}，红线一/单一写者）"
            )
        assert_offline_evolution(writer, "prompt_publish" if kind == "prompt" else "policy_publish")

    @staticmethod
    def _require_lifecycle(writer: str) -> None:
        if writer != WRITER_LIFECYCLE:
            raise SingleWriterViolation(
                f"进化版本生命周期只能由 SA-08 执行（写者={writer}，单一写者）"
            )

    # ------------------------------------------------------------------ 发布与生命周期
    def publish_version(
        self,
        slot_id: str,
        content: Any,
        *,
        author: str = WRITER_PUBLISH,
        parent_version: str | None = None,
        candidate_id: str = "",
        evidence: list[str] | None = None,
        note: str = "",
    ) -> dict:
        spec = self.slot(slot_id)
        self._require_publish(author, spec.kind)
        with self._lock:
            seq = self._slot_seq.get(slot_id, 1) + 1
            version_id = f"{spec.version_prefix}-r{seq}"
            if parent_version is None:
                try:
                    parent_version = self.active_version(slot_id)
                except KeyError:
                    parent_version = None
            rec = {
                "version_id": version_id,
                "slot_id": slot_id,
                "kind": spec.kind,
                "agent": spec.agent,
                "name": spec.name,
                "risk_class": spec.risk_class,
                "content": copy.deepcopy(content),
                "content_hash": canonical_hash(content),
                "parent_version": parent_version,
                "status": "shadow",
                "gray": False,
                "author": author,
                "created_at_ms": self._now(),
                "applied_at_ms": None,
                "candidate_id": candidate_id or version_id,
                "evidence": list(evidence or []),
                "note": note,
                "lifecycle_note": "",
                "approval": None,
            }
            self._records[version_id] = rec
            self._slot_order.setdefault(slot_id, []).append(version_id)
            self._slot_seq[slot_id] = seq
            self._emit("registry.create", {"record": copy.deepcopy(rec)})
            self._enforce_retention(slot_id)
            return copy.deepcopy(rec)

    def mark_gray(
        self,
        version_id: str,
        *,
        writer: str = WRITER_LIFECYCLE,
        reason: str = "",
        approval: Any = None,
    ) -> dict:
        self._require_lifecycle(writer)
        with self._lock:
            rec = self._records.get(version_id)
            if rec is None:
                raise KeyError(f"未知进化版本: {version_id}")
            if rec["status"] not in ("shadow", "gray"):
                raise ValueError(f"仅影子版本可进入灰度（当前={rec['status']}）")
            rec["status"] = "gray"
            rec["gray"] = True
            rec["gray_started_at_ms"] = self._now()
            rec["lifecycle_note"] = reason
            if approval is not None:
                rec["approval"] = copy.deepcopy(approval)
            payload = {
                "slot_id": rec["slot_id"],
                "updates": [copy.deepcopy(rec)],
                "previous_active": self._previous_active.get(rec["slot_id"]),
            }
            self._emit("registry.update", payload)
            return copy.deepcopy(rec)

    def activate(
        self,
        version_id: str,
        *,
        writer: str = WRITER_LIFECYCLE,
        reason: str = "",
        approval: Any = None,
    ) -> dict:
        self._require_lifecycle(writer)
        with self._lock:
            rec = self._records.get(version_id)
            if rec is None:
                raise KeyError(f"未知进化版本: {version_id}")
            if rec["status"] == "active":
                return copy.deepcopy(rec)
            if rec["status"] in ("evicted", "rejected"):
                raise ValueError(f"版本状态不可转正: {rec['status']}")
            slot_id = rec["slot_id"]
            updates: list[dict] = []
            old_active = self.active_version(slot_id)
            if old_active and old_active != version_id:
                old = self._records[old_active]
                old["status"] = "retired"
                old["gray"] = False
                self._previous_active[slot_id] = old_active
                updates.append(copy.deepcopy(old))
            rec["status"] = "active"
            rec["gray"] = False
            rec["applied_at_ms"] = self._now()
            rec["lifecycle_note"] = reason
            if approval is not None:
                rec["approval"] = copy.deepcopy(approval)
            updates.append(copy.deepcopy(rec))
            self._register_current_sets()
            payload = {
                "slot_id": slot_id,
                "updates": updates,
                "previous_active": self._previous_active.get(slot_id),
            }
            self._emit("registry.update", payload)
            return copy.deepcopy(rec)

    def rollback(
        self,
        target_version: str,
        *,
        writer: str = WRITER_LIFECYCLE,
        reason: str = "",
        approval: Any = None,
    ) -> dict:
        self._require_lifecycle(writer)
        with self._lock:
            target = self._records.get(target_version)
            if target is None:
                raise KeyError(f"未知进化版本: {target_version}")
            if target["status"] in ("evicted", "rejected"):
                raise ValueError(f"目标版本不可回滚: {target['status']}")
            slot_id = target["slot_id"]
            current = self.active_version(slot_id)
            if current == target_version:
                raise ValueError("目标版本已是现役版本")
            old = self._records[current]
            old["status"] = "rolled_back"
            old["gray"] = False
            target["status"] = "active"
            target["gray"] = False
            target["applied_at_ms"] = self._now()
            target["lifecycle_note"] = reason
            if approval is not None:
                target["approval"] = copy.deepcopy(approval)
            # 回滚后的“上一现役”指向目标版本原本的前驱（避免连续回滚来回切换）
            parent = target.get("parent_version")
            parent_rec = self._records.get(parent) if parent else None
            if (
                parent and parent != target_version
                and parent_rec is not None
                and parent_rec.get("status") in ("retired", "rolled_back")
            ):
                self._previous_active[slot_id] = parent
            else:
                self._previous_active[slot_id] = None
            self._register_current_sets()
            updates = [copy.deepcopy(old), copy.deepcopy(target)]
            payload = {
                "slot_id": slot_id,
                "updates": updates,
                "previous_active": self._previous_active.get(slot_id),
            }
            self._emit("registry.update", payload)
            return {
                "slot_id": slot_id,
                "from_version": current,
                "to_version": target_version,
                "reason": reason,
            }

    def retire(
        self,
        version_id: str,
        *,
        writer: str = WRITER_LIFECYCLE,
        reason: str = "",
    ) -> dict:
        self._require_lifecycle(writer)
        with self._lock:
            rec = self._records.get(version_id)
            if rec is None:
                raise KeyError(f"未知进化版本: {version_id}")
            if rec["status"] == "active":
                raise ValueError("现役版本不可直接退役，请先回滚/转正其他版本")
            rec["status"] = "retired"
            rec["gray"] = False
            rec["lifecycle_note"] = reason
            payload = {
                "slot_id": rec["slot_id"],
                "updates": [copy.deepcopy(rec)],
                "previous_active": self._previous_active.get(rec["slot_id"]),
            }
            self._emit("registry.update", payload)
            return copy.deepcopy(rec)

    def reject(
        self,
        version_id: str,
        *,
        writer: str = WRITER_LIFECYCLE,
        reason: str = "",
    ) -> dict:
        self._require_lifecycle(writer)
        with self._lock:
            rec = self._records.get(version_id)
            if rec is None:
                raise KeyError(f"未知进化版本: {version_id}")
            if rec["status"] == "active":
                raise ValueError("现役版本不可 reject")
            rec["status"] = "rejected"
            rec["gray"] = False
            rec["lifecycle_note"] = reason
            payload = {
                "slot_id": rec["slot_id"],
                "updates": [copy.deepcopy(rec)],
                "previous_active": self._previous_active.get(rec["slot_id"]),
            }
            self._emit("registry.update", payload)
            return copy.deepcopy(rec)

    # ------------------------------------------------------------------ 查询
    def get(self, version_id: str) -> dict:
        rec = self._records.get(version_id)
        if rec is None:
            raise KeyError(f"未知进化版本: {version_id}")
        return copy.deepcopy(rec)

    def status(self, version_id: str) -> str:
        return self.get(version_id)["status"]

    def records(self) -> list[dict]:
        with self._lock:
            return [copy.deepcopy(r) for r in self._records.values()]

    def versions(self, slot_id: str) -> list[dict]:
        with self._lock:
            return [
                copy.deepcopy(self._records[vid])
                for vid in self._slot_order.get(slot_id, [])
                if vid in self._records
            ]

    def active_record(self, slot_id: str) -> dict:
        with self._lock:
            for vid in self._slot_order.get(slot_id, []):
                rec = self._records.get(vid)
                if rec is not None and rec["status"] == "active":
                    return copy.deepcopy(rec)
            raise KeyError(f"槽位无现役版本: {slot_id}")

    def active_version(self, slot_id: str) -> str:
        return self.active_record(slot_id)["version_id"]

    def active_content(self, slot_id: str) -> Any:
        return self.active_record(slot_id)["content"]

    def previous_active_version(self, slot_id: str) -> str | None:
        with self._lock:
            current = self.active_version(slot_id)
            if slot_id in self._previous_active:
                cand = self._previous_active.get(slot_id)
                if not cand or cand == current:
                    return None
                rec = self._records.get(cand)
                if rec is None or rec["status"] not in ("retired", "rolled_back"):
                    return None
                return cand
            for vid in reversed(self._slot_order.get(slot_id, [])):
                rec = self._records.get(vid)
                if rec is not None and vid != current and rec["status"] in ("retired", "rolled_back"):
                    return vid
            return None

    def previous_active_record(self, slot_id: str) -> dict | None:
        vid = self.previous_active_version(slot_id)
        return self.get(vid) if vid else None

    def _enforce_retention(self, slot_id: str) -> None:
        order = self._slot_order.get(slot_id, [])
        active = None
        for vid in order:
            rec = self._records.get(vid)
            if rec is not None and rec["status"] == "active":
                active = vid
                break
        prev = self._previous_active.get(slot_id)
        updates: list[dict] = []
        retained = [v for v in order if self._records.get(v, {}).get("status") != "evicted"]
        for vid in retained:
            if len([v for v in retained if self._records[v]["status"] != "evicted"]) <= self.retain:
                break
            if vid in (active, prev):
                continue
            rec = self._records[vid]
            if rec["status"] in ("retired", "rolled_back", "shadow"):
                rec["status"] = "evicted"
                rec["gray"] = False
                rec["lifecycle_note"] = "retention_evicted"
                updates.append(copy.deepcopy(rec))
        if updates:
            self._emit(
                "registry.update",
                {
                    "slot_id": slot_id,
                    "updates": updates,
                    "previous_active": prev,
                },
            )

    # ------------------------------------------------------------------ 集合版本（bundle 引用）
    def _mapping(self, kind: str) -> dict[str, str]:
        ids = PROMPT_SLOT_IDS if kind == "prompt" else POLICY_SLOT_IDS
        return {sid: self.active_version(sid) for sid in ids}

    def _history(self, kind: str) -> dict[str, dict]:
        return self._prompt_set_history if kind == "prompt" else self._policy_set_history

    @staticmethod
    def _set_version_id(kind: str, mapping: dict[str, str]) -> str:
        digest = canonical_hash(mapping)
        tag = "PSET" if kind == "prompt" else "PLSET"
        return f"{tag}-{digest[:12]}"

    def _set_version_for(self, kind: str, mapping: dict[str, str]) -> str:
        set_version = self._set_version_id(kind, mapping)
        self._history(kind)[set_version] = copy.deepcopy(mapping)
        return set_version

    def _register_current_sets(self) -> None:
        """把当前现役映射登记进集合历史（幂等；生命周期变化与重放时调用）。"""
        self._set_version_for("prompt", self._mapping("prompt"))
        self._set_version_for("policy", self._mapping("policy"))

    def prompt_set_snapshot(self) -> dict[str, str]:
        with self._lock:
            return self._mapping("prompt")

    def policy_set_snapshot(self) -> dict[str, str]:
        with self._lock:
            return self._mapping("policy")

    def current_prompt_set_version(self) -> str:
        """只读计算当前提示词集合版本，不登记历史（供状态查询使用）。"""
        with self._lock:
            return self._set_version_id("prompt", self._mapping("prompt"))

    def current_policy_set_version(self) -> str:
        """只读计算当前策略集合版本，不登记历史（供状态查询使用）。"""
        with self._lock:
            return self._set_version_id("policy", self._mapping("policy"))

    def prompt_set_version(self) -> str:
        with self._lock:
            return self._set_version_for("prompt", self._mapping("prompt"))

    def policy_set_version(self) -> str:
        with self._lock:
            return self._set_version_for("policy", self._mapping("policy"))

    def rollback_to_set(
        self,
        kind: str,
        set_version: str,
        *,
        writer: str = WRITER_LIFECYCLE,
        reason: str = "",
    ) -> list[dict]:
        if writer != WRITER_LIFECYCLE:
            raise SingleWriterViolation(
                f"进化集合回滚只能由 SA-08 执行（写者={writer}，单一写者）"
            )
        mapping = self._history(kind).get(set_version)
        if mapping is None:
            raise KeyError(f"未知集合版本: {set_version}")
        changes: list[dict] = []
        with self._lock:
            for slot_id, target in mapping.items():
                if slot_id not in SLOT_SPECS:
                    continue
                current = self.active_version(slot_id)
                if current == target:
                    continue
                trec = self._records.get(target)
                crec = self._records.get(current)
                if trec is None or crec is None:
                    continue
                if trec["status"] in ("evicted", "rejected"):
                    continue
                crec["status"] = "rolled_back"
                crec["gray"] = False
                trec["status"] = "active"
                trec["gray"] = False
                trec["applied_at_ms"] = self._now()
                trec["lifecycle_note"] = reason
                parent = trec.get("parent_version")
                parent_rec = self._records.get(parent) if parent else None
                if (
                    parent and parent != target
                    and parent_rec is not None
                    and parent_rec.get("status") in ("retired", "rolled_back")
                ):
                    self._previous_active[slot_id] = parent
                else:
                    self._previous_active[slot_id] = None
                payload = {
                    "slot_id": slot_id,
                    "updates": [copy.deepcopy(crec), copy.deepcopy(trec)],
                    "previous_active": self._previous_active.get(slot_id),
                }
                self._emit("registry.update", payload)
                changes.append(
                    {"slot_id": slot_id, "from_version": current, "to_version": target}
                )
            if changes:
                self._register_current_sets()
        return changes

    # ------------------------------------------------------------------ 序列化/重放
    def export_state(self) -> dict:
        with self._lock:
            return {
                "records": [copy.deepcopy(r) for r in self._records.values()],
                "slot_orders": {k: list(v) for k, v in self._slot_order.items()},
                "previous_active": dict(self._previous_active),
                "slot_seq": dict(self._slot_seq),
                "prompt_set_history": copy.deepcopy(self._prompt_set_history),
                "policy_set_history": copy.deepcopy(self._policy_set_history),
            }

    def load_state(self, state: dict) -> None:
        with self._lock:
            self._records = {}
            self._slot_order = {}
            self._previous_active = {}
            self._slot_seq = {}
            self._prompt_set_history = {}
            self._policy_set_history = {}
            for rec in state.get("records", []):
                rec_copy = copy.deepcopy(rec)
                self._records[rec_copy["version_id"]] = rec_copy
            orders = state.get("slot_orders") or {}
            for slot_id in SLOT_IDS:
                order = list(orders.get(slot_id, []))
                if not order:
                    order = [
                        vid
                        for vid, rec in self._records.items()
                        if rec.get("slot_id") == slot_id
                    ]
                self._slot_order[slot_id] = order
            for slot_id in SLOT_IDS:
                seq = int(state.get("slot_seq", {}).get(slot_id, 0))
                if seq <= 0:
                    seq = 1
                for vid in self._slot_order.get(slot_id, []):
                    m = re.search(r"-r(\d+)$", vid)
                    if m:
                        seq = max(seq, int(m.group(1)))
                self._slot_seq[slot_id] = seq
            self._previous_active = dict(state.get("previous_active", {}))
            self._prompt_set_history = copy.deepcopy(state.get("prompt_set_history", {}))
            self._policy_set_history = copy.deepcopy(state.get("policy_set_history", {}))

    def _track_seq(self, rec: dict) -> None:
        slot_id = rec.get("slot_id")
        vid = rec.get("version_id", "")
        if slot_id not in SLOT_SPECS:
            return
        m = re.search(r"-r(\d+)$", vid)
        if m:
            self._slot_seq[slot_id] = max(self._slot_seq.get(slot_id, 1), int(m.group(1)))

    def apply_record(self, record: dict) -> None:
        with self._lock:
            rec = copy.deepcopy(record)
            vid = rec["version_id"]
            self._records[vid] = rec
            slot_id = rec["slot_id"]
            order = self._slot_order.setdefault(slot_id, [])
            if vid not in order:
                order.append(vid)
            self._track_seq(rec)
            self._register_current_sets()

    def apply_update(self, payload: dict) -> None:
        with self._lock:
            for rec in payload.get("updates", []):
                rec_copy = copy.deepcopy(rec)
                vid = rec_copy["version_id"]
                self._records[vid] = rec_copy
                slot_id = rec_copy["slot_id"]
                order = self._slot_order.setdefault(slot_id, [])
                if vid not in order:
                    order.append(vid)
                self._track_seq(rec_copy)
            prev = payload.get("previous_active")
            slot_id = payload.get("slot_id")
            if slot_id in SLOT_SPECS and "previous_active" in payload:
                self._previous_active[slot_id] = prev
            self._register_current_sets()


class PromptRegistry:
    """在线子体只读视图：按 (agent, task) 渲染当前现役提示词模板。"""

    def __init__(self, registry: EvolutionRegistry):
        self.registry = registry

    def render(self, agent: str, task: str, **variables: Any) -> RenderedPrompt:
        slot_id = f"prompt:{agent}:{task}"
        spec = self.registry.slot(slot_id)
        if spec.kind != "prompt":
            raise KeyError(f"槽位不是提示词: {slot_id}")
        rec = self.registry.active_record(slot_id)
        template = rec["content"]
        try:
            text = template.format(**variables)
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"提示词模板渲染失败[{slot_id}]: {exc}") from exc
        return RenderedPrompt(
            text=text,
            slot_id=slot_id,
            version_id=rec["version_id"],
            template_hash=rec["content_hash"],
        )

    def template(self, agent: str, task: str) -> str:
        slot_id = f"prompt:{agent}:{task}"
        return self.registry.active_content(slot_id)


class PolicyRegistry:
    """在线子体只读视图：按槽位读取当前现役策略值。"""

    def __init__(self, registry: EvolutionRegistry):
        self.registry = registry

    def value(self, slot_id: str, default: Any = None) -> Any:
        try:
            spec = self.registry.slot(slot_id)
            if spec.kind != "policy":
                return default
            return self.registry.active_content(slot_id)
        except KeyError:
            return default

    def active_version(self, slot_id: str) -> str:
        try:
            if self.registry.slot(slot_id).kind != "policy":
                return ""
            return self.registry.active_version(slot_id)
        except KeyError:
            return ""

    def policy_set_version(self) -> str:
        return self.registry.policy_set_version()
