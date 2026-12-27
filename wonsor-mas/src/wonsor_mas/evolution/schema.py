"""自进化槽位定义、基础版本与公共数据结构。

阶段范围：4 个提示词槽（A 类，自动转正仅需预授权+灰度达标）与 7 个低风险
策略槽（B 类，必须双签）。安全内核（红线/权限/门控/预算/契约/结论四要素等）
不在槽位注册表中，属于永久不可变（C 类）区域。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def version_prefix(kind: str, agent: str, name: str) -> str:
    tag = "PRM" if kind == "prompt" else "POL"
    return f"{tag}-{agent.replace('-', '')}-{name}"


@dataclass(frozen=True)
class SlotSpec:
    slot_id: str
    kind: str  # "prompt" | "policy"
    agent: str
    name: str
    risk_class: str  # "A" | "B" | "C"
    default_content: Any
    description: str = ""
    required_vars: tuple[str, ...] = ()
    allowed_vars: tuple[str, ...] = ()
    feedback_task_keys: tuple[str, ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    max_delta: float | None = None
    integer: bool = False
    version_prefix: str = ""

    def __post_init__(self) -> None:
        if not self.version_prefix:
            object.__setattr__(self, "version_prefix", version_prefix(self.kind, self.agent, self.name))
        if not self.allowed_vars:
            object.__setattr__(self, "allowed_vars", self.required_vars)

    @property
    def baseline_version_id(self) -> str:
        return f"{self.version_prefix}-r1"

    def to_dict(self) -> dict:
        return {
            "slot_id": self.slot_id,
            "kind": self.kind,
            "agent": self.agent,
            "name": self.name,
            "risk_class": self.risk_class,
            "default_content": self.default_content,
            "description": self.description,
            "required_vars": list(self.required_vars),
            "allowed_vars": list(self.allowed_vars),
            "feedback_task_keys": list(self.feedback_task_keys),
            "min_value": self.min_value,
            "max_value": self.max_value,
            "max_delta": self.max_delta,
            "integer": self.integer,
            "version_prefix": self.version_prefix,
            "baseline_version_id": self.baseline_version_id,
        }


@dataclass(frozen=True)
class GuardVerdict:
    allowed: bool
    reason: str
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"allowed": self.allowed, "reason": self.reason, "detail": dict(self.detail)}


@dataclass(frozen=True)
class RenderedPrompt:
    text: str
    slot_id: str
    version_id: str
    template_hash: str


@dataclass
class Candidate:
    candidate_id: str
    slot_id: str
    risk_class: str
    base_version: str
    candidate_version: str
    proposed_content: Any
    rationale: str = ""
    evidence: list[str] = field(default_factory=list)
    created_at_ms: float = 0.0
    created_by: str = "SA-05"
    status: str = "created"
    guard: dict = field(default_factory=dict)
    eval_report: dict = field(default_factory=dict)
    promotion: dict = field(default_factory=dict)
    evaluated_at_ms: float | None = None
    run_count: int = 0

    def to_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "slot_id": self.slot_id,
            "risk_class": self.risk_class,
            "base_version": self.base_version,
            "candidate_version": self.candidate_version,
            "proposed_content": self.proposed_content,
            "rationale": self.rationale,
            "evidence": list(self.evidence),
            "created_at_ms": self.created_at_ms,
            "created_by": self.created_by,
            "status": self.status,
            "guard": dict(self.guard),
            "eval_report": dict(self.eval_report),
            "promotion": dict(self.promotion),
            "evaluated_at_ms": self.evaluated_at_ms,
            "run_count": self.run_count,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Candidate":
        return cls(
            candidate_id=data["candidate_id"],
            slot_id=data["slot_id"],
            risk_class=data.get("risk_class", ""),
            base_version=data.get("base_version", ""),
            candidate_version=data.get("candidate_version", ""),
            proposed_content=data.get("proposed_content"),
            rationale=data.get("rationale", ""),
            evidence=list(data.get("evidence", [])),
            created_at_ms=float(data.get("created_at_ms", 0.0)),
            created_by=data.get("created_by", "SA-05"),
            status=data.get("status", "created"),
            guard=dict(data.get("guard", {})),
            eval_report=dict(data.get("eval_report", {})),
            promotion=dict(data.get("promotion", {})),
            evaluated_at_ms=data.get("evaluated_at_ms"),
            run_count=int(data.get("run_count", 0)),
        )


# --------------------------------------------------------------------------- 槽位表
PROMPT_SLOT_DEFAULTS: tuple[SlotSpec, ...] = (
    SlotSpec(
        slot_id="prompt:SA-03:8d_d4_d6",
        kind="prompt",
        agent="SA-03",
        name="8d_d4_d6",
        risk_class="A",
        default_content="seam={seam_id} verdict={verdict} category={category} causes={causes} pattern={pattern}",
        description="SA-03 异常归因 D4–D6 文本整理提示词（不改判，结论以结构化结果为准）",
        required_vars=("seam_id", "verdict", "category", "causes", "pattern"),
        feedback_task_keys=("anomaly",),
    ),
    SlotSpec(
        slot_id="prompt:SA-03:drift_review",
        kind="prompt",
        agent="SA-03",
        name="drift_review",
        risk_class="A",
        default_content="alert metric={metric} value={value} threshold={threshold} severity={severity} category={category}",
        description="SA-03 漂移复核意见提示词",
        required_vars=("metric", "value", "threshold", "severity", "category"),
        feedback_task_keys=("drift",),
    ),
    SlotSpec(
        slot_id="prompt:SA-06:8d_final",
        kind="prompt",
        agent="SA-06",
        name="8d_final",
        risk_class="A",
        default_content="seam={seam_id} verdict={verdict} category={category} causes={causes}",
        description="SA-06 8D 成文提示词（延续 SA-03 结构化结论）",
        required_vars=("seam_id", "verdict", "category", "causes"),
        feedback_task_keys=("finalize_8d", "drift"),
    ),
    SlotSpec(
        slot_id="prompt:SA-06:knowledge_qa",
        kind="prompt",
        agent="SA-06",
        name="knowledge_qa",
        risk_class="A",
        default_content="query={query} top={mode_code} {name} root_cause={root_cause}",
        description="SA-06 知识问答提示词（只依据检索出处作答，无出处即不确定）",
        required_vars=("query", "mode_code", "name", "root_cause"),
        feedback_task_keys=("qa",),
    ),
)

POLICY_SLOT_DEFAULTS: tuple[SlotSpec, ...] = (
    SlotSpec(
        slot_id="policy:SA-08:drift_reject_rate",
        kind="policy",
        agent="SA-08",
        name="drift_reject_rate",
        risk_class="B",
        default_content=0.15,
        description="SA-08 漂移告警：拒识率阈值（低于红线二偏差 0.1mm 之外的软策略）",
        feedback_task_keys=("drift",),
        min_value=0.05,
        max_value=0.30,
        max_delta=0.05,
    ),
    SlotSpec(
        slot_id="policy:SA-08:drift_confidence_drop",
        kind="policy",
        agent="SA-08",
        name="drift_confidence_drop",
        risk_class="B",
        default_content=0.20,
        description="SA-08 漂移告警：平均置信度下降阈值",
        feedback_task_keys=("drift",),
        min_value=0.10,
        max_value=0.35,
        max_delta=0.05,
    ),
    SlotSpec(
        slot_id="policy:SA-04:verify_tolerance_mm",
        kind="policy",
        agent="SA-04",
        name="verify_tolerance_mm",
        risk_class="B",
        default_content=0.2,
        description="SA-04 下一缝验证收敛容差（mm）",
        feedback_task_keys=("anomaly", "weld", "verify"),
        min_value=0.10,
        max_value=0.30,
        max_delta=0.05,
    ),
    SlotSpec(
        slot_id="policy:SA-01:signal_loss_reject_ratio",
        kind="policy",
        agent="SA-01",
        name="signal_loss_reject_ratio",
        risk_class="B",
        default_content=0.20,
        description="SA-01 信号丢失拒判比例阈值（超出即标记 signal_loss 并拒判转人工）",
        feedback_task_keys=("anomaly", "weld"),
        min_value=0.10,
        max_value=0.30,
        max_delta=0.05,
    ),
    SlotSpec(
        slot_id="policy:SA-04:candidate_pool_size",
        kind="policy",
        agent="SA-04",
        name="candidate_pool_size",
        risk_class="B",
        default_content=5,
        description="SA-04 调参候选池大小（候选生成/排序与门控循环截断上限 ≤5）",
        feedback_task_keys=("anomaly", "weld"),
        min_value=1,
        max_value=5,
        max_delta=1,
        integer=True,
    ),
    SlotSpec(
        slot_id="policy:SA-05:exploration_quota",
        kind="policy",
        agent="SA-05",
        name="exploration_quota",
        risk_class="B",
        default_content=0.15,
        description="SA-05 探索试验配额（永久硬顶 15%，不得突破）",
        feedback_task_keys=("calibration",),
        min_value=0.05,
        max_value=0.15,
        max_delta=0.05,
    ),
    SlotSpec(
        slot_id="policy:SA-06:knowledge_citation_top_k",
        kind="policy",
        agent="SA-06",
        name="knowledge_citation_top_k",
        risk_class="B",
        default_content=3,
        description="SA-06 知识问答失效模式库引用条数 top-k（1–5）",
        feedback_task_keys=("qa",),
        min_value=1,
        max_value=5,
        max_delta=1,
        integer=True,
    ),
)

SLOT_SPECS: dict[str, SlotSpec] = {
    spec.slot_id: spec for spec in (*PROMPT_SLOT_DEFAULTS, *POLICY_SLOT_DEFAULTS)
}
SLOT_IDS: tuple[str, ...] = tuple(SLOT_SPECS.keys())
PROMPT_SLOT_IDS: tuple[str, ...] = tuple(s.slot_id for s in PROMPT_SLOT_DEFAULTS)
POLICY_SLOT_IDS: tuple[str, ...] = tuple(s.slot_id for s in POLICY_SLOT_DEFAULTS)
