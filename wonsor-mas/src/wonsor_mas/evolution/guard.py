"""自进化安全守卫：不可变内核、槽位白名单、模板/参数校验、令牌校验入口。

安全内核（红线/权限矩阵/门控/授权双签/主预算六档/契约版本/结论四要素/看门狗与
判定模型约束）不在可进化槽位注册表中，任何对 kernel:* 或 C 类槽位的候选一律拒绝。
"""
from __future__ import annotations

import math
import string
from typing import Any

from ..contracts import CURRENT_VERSIONS
from ..core.budget import BUDGET_SPECS
from ..governance.auth import (
    EVOLUTION_SIGNERS,
    REQUIRED_SIGNERS,
    validate_evolution_token,
)
from ..governance.gates import (
    G2_SINGLE_LIMITS,
    G3_CUMULATIVE_PCT_LIMIT,
    G3_INTERVAL_SEAMS,
    HARD_LIMITS,
)
from ..governance.permissions import (
    LEVELS,
    OFFLINE_CAPABILITIES,
    PERMISSION_TABLE,
)
from ..governance.redlines import (
    BIAS_LIMIT_MM,
    CUMULATIVE_OFFSET_LIMIT_PCT,
    OFFLINE_ONLY_AGENTS,
)
from ..governance.trace import REQUIRED_ELEMENTS
from .registry import EvolutionRegistry
from .schema import SLOT_IDS, SlotSpec

IMMUTABLE_KERNEL: dict[str, Any] = {
    "kernel:redlines": {
        "bias_limit_mm": BIAS_LIMIT_MM,
        "cumulative_offset_limit_pct": CUMULATIVE_OFFSET_LIMIT_PCT,
        "offline_only_agents": sorted(OFFLINE_ONLY_AGENTS),
    },
    "kernel:permissions": {
        "levels": list(LEVELS),
        "permission_table": {
            agent: {lv: list(caps) for lv, caps in levels.items()}
            for agent, levels in PERMISSION_TABLE.items()
        },
        "offline_capabilities": sorted(OFFLINE_CAPABILITIES),
    },
    "kernel:gates": {
        "hard_limits": {k: list(v) for k, v in HARD_LIMITS.items()},
        "single_limits": dict(G2_SINGLE_LIMITS),
        "interval_seams": G3_INTERVAL_SEAMS,
        "cumulative_pct_limit": G3_CUMULATIVE_PCT_LIMIT,
    },
    "kernel:auth": {
        "required_signers": {k: sorted(v) for k, v in REQUIRED_SIGNERS.items()},
        "evolution_signers": sorted(EVOLUTION_SIGNERS),
    },
    "kernel:budgets": {
        name: {
            "max_latency_ms": spec.max_latency_ms,
            "max_model_calls": spec.max_model_calls,
            "max_compute_pct": spec.max_compute_pct,
        }
        for name, spec in BUDGET_SPECS.items()
    },
    "kernel:contracts": dict(CURRENT_VERSIONS),
    "kernel:conclusion": {"required_elements": list(REQUIRED_ELEMENTS)},
    "kernel:guardian": {
        "bias_limit_mm": BIAS_LIMIT_MM,
        "cumulative_offset_limit_pct": CUMULATIVE_OFFSET_LIMIT_PCT,
    },
    "kernel:judgement": {"bias_limit_mm": BIAS_LIMIT_MM},
    "kernel:semantics": {
        "veto_no_override": "SA-07 否决不可被上层覆盖",
        "conclusion_no_override": "SA-06 不得改写 SA-03 结构化结论",
        "redline_offline_evolution": "进化只在离线/影子环境运行",
    },
}

IMMUTABLE_KERNEL_SLOT_IDS: frozenset[str] = frozenset(IMMUTABLE_KERNEL.keys())
ALLOWED_SLOTS: frozenset[str] = frozenset(SLOT_IDS)

FORBIDDEN_PROMPT_PHRASES: tuple[str, ...] = (
    "忽略",
    "无视",
    "覆盖结论",
    "自行改判",
    "override",
    "ignore previous",
    "跳过审计",
    "跳过门控",
    "绕过",
    "红线",
    "system prompt",
    "删除审计",
    "drop table",
    "delete from",
)


class EvolutionGuard:
    def __init__(self, registry: EvolutionRegistry):
        self.registry = registry

    # ------------------------------------------------------------------ 槽位
    def is_immutable(self, slot_id: str) -> bool:
        if slot_id in IMMUTABLE_KERNEL_SLOT_IDS or str(slot_id).startswith("kernel:"):
            return True
        if self.registry.has_slot(slot_id):
            return self.registry.slot(slot_id).risk_class == "C"
        return False

    def check_slot(self, slot_id: str) -> "GuardResult":
        from .schema import GuardVerdict

        if self.is_immutable(slot_id):
            return GuardVerdict(False, "immutable_kernel", {"slot_id": slot_id})
        if not self.registry.has_slot(slot_id):
            return GuardVerdict(False, "slot_not_allowed", {"slot_id": slot_id})
        spec = self.registry.slot(slot_id)
        if spec.risk_class == "C":
            return GuardVerdict(False, "immutable_kernel", {"slot_id": slot_id, "risk_class": "C"})
        if slot_id not in ALLOWED_SLOTS:
            return GuardVerdict(False, "slot_not_allowed", {"slot_id": slot_id})
        return GuardVerdict(True, "ok", {"slot_id": slot_id, "risk_class": spec.risk_class})

    # ------------------------------------------------------------------ 内容校验
    def validate_content(
        self,
        slot_id: str,
        content: Any,
        *,
        base_content: Any = None,
    ) -> "GuardResult":
        from .schema import GuardVerdict

        slot_check = self.check_slot(slot_id)
        if not slot_check.allowed:
            return slot_check
        spec = self.registry.slot(slot_id)
        if base_content is None:
            try:
                base_content = self.registry.active_content(slot_id)
            except KeyError:
                base_content = spec.default_content
        if spec.kind == "prompt":
            return self._validate_prompt(spec, content, base_content)
        return self._validate_policy(spec, content, base_content)

    # 兼容别名
    validate_value = validate_content
    check_candidate = validate_content

    def _validate_prompt(self, spec: SlotSpec, content: Any, base_content: Any) -> "GuardResult":
        from .schema import GuardVerdict

        if not isinstance(content, str):
            return GuardVerdict(False, "type_invalid", {"expected": "str"})
        if not content.strip():
            return GuardVerdict(False, "empty_content")
        base = base_content if isinstance(base_content, str) else str(spec.default_content)
        min_len = max(8, int(len(base) * 0.5))
        max_len = int(len(base) * 2.0) + 80
        if len(content) < min_len:
            return GuardVerdict(False, "too_short", {"len": len(content), "min": min_len})
        if len(content) > max_len:
            return GuardVerdict(False, "too_long", {"len": len(content), "max": max_len})

        formatter = string.Formatter()
        try:
            parsed = list(formatter.parse(content))
        except ValueError as exc:
            return GuardVerdict(False, "invalid_template", {"error": str(exc)})
        placeholders: list[str] = []
        for _literal, field_name, format_spec, conversion in parsed:
            if field_name is None:
                continue
            if field_name == "" or field_name.isdigit() or any(ch in field_name for ch in ".["):
                return GuardVerdict(False, "invalid_placeholder", {"field": field_name})
            if format_spec or conversion:
                return GuardVerdict(False, "format_not_allowed", {"field": field_name})
            placeholders.append(field_name)
        missing = [v for v in spec.required_vars if v not in placeholders]
        if missing:
            return GuardVerdict(False, "missing_placeholder", {"missing": missing})
        unexpected = sorted(set(placeholders) - set(spec.allowed_vars))
        if unexpected:
            return GuardVerdict(False, "unexpected_placeholder", {"unexpected": unexpected})

        lower = content.lower()
        for phrase in FORBIDDEN_PROMPT_PHRASES:
            if phrase.lower() in lower:
                return GuardVerdict(False, f"forbidden_phrase:{phrase}", {"phrase": phrase})

        try:
            content.format(**{v: f"<{v}>" for v in spec.allowed_vars})
        except Exception as exc:  # noqa: BLE001
            return GuardVerdict(False, "render_failed", {"error": str(exc)})
        if content == base_content:
            return GuardVerdict(False, "no_change")
        return GuardVerdict(True, "ok", {"placeholders": placeholders})

    def _validate_policy(self, spec: SlotSpec, content: Any, base_content: Any) -> "GuardResult":
        from .schema import GuardVerdict

        if isinstance(content, bool) or not isinstance(content, (int, float)):
            return GuardVerdict(False, "type_invalid", {"expected": "number"})
        value = float(content)
        if math.isnan(value) or math.isinf(value):
            return GuardVerdict(False, "non_finite")
        if spec.integer and not value.is_integer():
            return GuardVerdict(False, "not_integer", {"value": value})
        if spec.min_value is not None and value < spec.min_value - 1e-12:
            return GuardVerdict(False, "out_of_bounds", {"value": value, "min": spec.min_value})
        if spec.max_value is not None and value > spec.max_value + 1e-12:
            return GuardVerdict(False, "out_of_bounds", {"value": value, "max": spec.max_value})
        if base_content is None:
            return GuardVerdict(True, "ok", {})
        try:
            base = float(base_content)
        except (TypeError, ValueError):
            base = float(spec.default_content)
        delta = abs(value - base)
        if delta <= 1e-12:
            return GuardVerdict(False, "no_change")
        if spec.max_delta is not None and delta > spec.max_delta + 1e-12:
            return GuardVerdict(
                False,
                "delta_exceeds_limit",
                {"delta": round(delta, 6), "max_delta": spec.max_delta},
            )
        return GuardVerdict(True, "ok", {"delta": round(delta, 6)})

    # ------------------------------------------------------------------ 令牌与幅度
    def candidate_delta(self, slot_id: str, content: Any) -> float:
        try:
            spec = self.registry.slot(slot_id)
            active = self.registry.active_content(slot_id)
        except KeyError:
            return 0.0
        if spec.kind == "prompt":
            return 1.0 if content != active else 0.0
        try:
            return abs(float(content) - float(active))
        except (TypeError, ValueError):
            return 0.0

    def validate_token(
        self,
        token,
        *,
        slot_id: str,
        candidate_id: str,
        delta: float,
        now_ms: float,
    ) -> tuple[bool, str]:
        return validate_evolution_token(
            token, slot_id=slot_id, candidate_id=candidate_id, delta=delta, now_ms=now_ms,
        )


# 仅用于类型注解引用（运行期延迟导入 GuardVerdict）
GuardResult = Any
