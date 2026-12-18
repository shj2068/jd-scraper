"""实时反馈驱动的自进化子系统（提示词 / 低风险策略版本管理）。

对外导出：
- 引擎：EvolutionEngine
- 版本注册表与只读视图：EvolutionRegistry, PromptRegistry, PolicyRegistry
- 槽位与数据结构：SLOT_SPECS, SLOT_IDS, PROMPT_SLOT_IDS, POLICY_SLOT_IDS,
  SlotSpec, GuardVerdict, RenderedPrompt, Candidate
- 反馈/守卫/影子评估/提议器/持久化：FeedbackLedger, record_matches_slot,
  EvolutionGuard, ShadowEvaluator, BoundedMutatorProposer, LLMProposer,
  EvolutionStore, IMMUTABLE_KERNEL, ALLOWED_SLOTS
- 离线预算：OFFLINE_BUDGET_NAME, OFFLINE_BUDGET_SPECS
"""
from __future__ import annotations

from ..governance.auth import (
    EVOLUTION_SIGNERS,
    EVOLUTION_SUBJECTS,
    validate_evolution_token,
)
from .budget import OFFLINE_BUDGET_NAME, OFFLINE_BUDGET_SPECS
from .engine import EvolutionEngine
from .evaluator import ShadowEvaluator
from .feedback import FeedbackLedger, record_matches_slot
from .guard import ALLOWED_SLOTS, IMMUTABLE_KERNEL, EvolutionGuard
from .proposer import BoundedMutatorProposer, LLMProposer
from .registry import (
    PolicyRegistry,
    PromptRegistry,
    EvolutionRegistry,
)
from .schema import (
    POLICY_SLOT_IDS,
    PROMPT_SLOT_IDS,
    SLOT_IDS,
    SLOT_SPECS,
    Candidate,
    GuardVerdict,
    RenderedPrompt,
    SlotSpec,
)
from .store import EvolutionStore, GENESIS_HASH

__all__ = [
    "EvolutionEngine",
    "EvolutionRegistry",
    "PromptRegistry",
    "PolicyRegistry",
    "RenderedPrompt",
    "EvolutionStore",
    "GENESIS_HASH",
    "FeedbackLedger",
    "record_matches_slot",
    "ShadowEvaluator",
    "EvolutionGuard",
    "BoundedMutatorProposer",
    "LLMProposer",
    "OFFLINE_BUDGET_NAME",
    "OFFLINE_BUDGET_SPECS",
    "SLOT_SPECS",
    "SLOT_IDS",
    "PROMPT_SLOT_IDS",
    "POLICY_SLOT_IDS",
    "SlotSpec",
    "GuardVerdict",
    "Candidate",
    "IMMUTABLE_KERNEL",
    "ALLOWED_SLOTS",
    "validate_evolution_token",
    "EVOLUTION_SIGNERS",
    "EVOLUTION_SUBJECTS",
]
