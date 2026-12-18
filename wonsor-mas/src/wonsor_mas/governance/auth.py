"""G6 双签授权：工程师预授权 + 当班确认；L3 需工艺与生产双签。

授权令牌带作用域（可改参数维度与最大幅度）与有效期；缺失/过期/越权一律
进入人工确认队列，超时不执行。令牌由审批服务签发（不属于八个子智能体）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..core.errors import ApprovalError
from ..core.ids import new_id

REQUIRED_SIGNERS: dict[str, frozenset[str]] = {
    "L2": frozenset({"process_engineer", "shift_confirm"}),
    "L3": frozenset({"process", "production"}),
}

# 策略与提示词版本转正专用：工艺 + 生产双签（独立 subject 防止与参数令牌混用）
EVOLUTION_SIGNERS: frozenset[str] = frozenset({"process", "production"})
EVOLUTION_SUBJECTS: tuple[str, ...] = ("prompt", "policy")
PARAM_SUBJECT = "param"


@dataclass(frozen=True)
class AuthToken:
    token_id: str
    level: str
    scope_dims: frozenset[str]
    max_delta: dict[str, float]
    signers: frozenset[str]
    issued_at_ms: float
    expires_at_ms: float
    seam_id: str | None = None
    note: str = ""
    subject: str = PARAM_SUBJECT
    slot_id: str = ""
    candidate_id: str = ""

    def is_expired(self, now_ms: float) -> bool:
        return now_ms > self.expires_at_ms

    def to_dict(self) -> dict:
        return {
            "token_id": self.token_id,
            "level": self.level,
            "scope_dims": sorted(self.scope_dims),
            "max_delta": dict(self.max_delta),
            "signers": sorted(self.signers),
            "issued_at_ms": self.issued_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "seam_id": self.seam_id,
            "note": self.note,
            "subject": self.subject,
            "slot_id": self.slot_id,
            "candidate_id": self.candidate_id,
        }


def validate_token(
    token: AuthToken,
    *,
    level: str,
    changes: dict[str, float],
    now_ms: float,
) -> tuple[bool, str]:
    """校验令牌是否覆盖本次候选变更；返回 (是否通过, 原因)。"""
    if token.is_expired(now_ms):
        return False, "expired"
    if token.level != level:
        return False, f"level_mismatch:{token.level}!={level}"
    required = REQUIRED_SIGNERS.get(level, frozenset())
    if not required.issubset(token.signers):
        return False, f"missing_signers:{sorted(required - token.signers)}"
    for dim, magnitude in changes.items():
        if magnitude <= 0:
            continue
        if dim not in token.scope_dims:
            return False, f"out_of_scope:{dim}"
        allowed = token.max_delta.get(dim)
        if allowed is None or magnitude > allowed + 1e-12:
            return False, f"exceeds_scope:{dim}:{magnitude:.6g}>{allowed}"
    return True, "ok"


def validate_evolution_token(
    token: AuthToken,
    *,
    slot_id: str,
    candidate_id: str,
    delta: float,
    now_ms: float,
) -> tuple[bool, str]:
    """校验进化预授权令牌：主题/槽位/候选绑定/双签/幅度上限/有效期。"""
    if token.is_expired(now_ms):
        return False, "expired"
    if token.subject not in EVOLUTION_SUBJECTS:
        return False, f"subject_mismatch:{token.subject}"
    if delta is None or float(delta) <= 0:
        return False, "no_change"
    if slot_id not in token.scope_dims:
        return False, f"out_of_scope:{slot_id}"
    if token.candidate_id and candidate_id and token.candidate_id != candidate_id:
        return False, f"candidate_mismatch:{token.candidate_id}!={candidate_id}"
    if not EVOLUTION_SIGNERS.issubset(token.signers):
        return False, f"missing_signers:{sorted(EVOLUTION_SIGNERS - token.signers)}"
    allowed = token.max_delta.get(slot_id)
    if allowed is None or float(delta) > float(allowed) + 1e-12:
        return False, f"exceeds_scope:{slot_id}:{float(delta):.6g}>{allowed}"
    return True, "ok"


class ApprovalService:
    """审批授权服务（表 8-1 I-14：双向，令牌带有效期与作用域）。"""

    def __init__(self, clock):
        self.clock = clock
        self._tokens: dict[str, AuthToken] = {}

    def grant_token(
        self,
        level: str,
        changes: dict[str, float],
        signers: Iterable[str],
        *,
        ttl_ms: float = 600_000.0,
        seam_id: str | None = None,
        note: str = "",
    ) -> AuthToken:
        if level not in REQUIRED_SIGNERS:
            raise ApprovalError(f"不支持的授权等级: {level}")
        signer_set = frozenset(signers)
        missing = REQUIRED_SIGNERS[level] - signer_set
        if missing:
            raise ApprovalError(f"{level} 双签缺少签认人: {sorted(missing)}")
        now = self.clock.now_ms()
        token = AuthToken(
            token_id=new_id("AUTH"),
            level=level,
            scope_dims=frozenset(changes.keys()),
            max_delta={k: float(v) for k, v in changes.items()},
            signers=signer_set,
            issued_at_ms=now,
            expires_at_ms=now + ttl_ms,
            seam_id=seam_id,
            note=note,
        )
        self._tokens[token.token_id] = token
        return token

    def grant_evolution_token(
        self,
        slot_id: str,
        max_delta: float,
        signers: Iterable[str],
        *,
        subject: str = "prompt",
        candidate_id: str = "",
        ttl_ms: float = 600_000.0,
        note: str = "",
    ) -> AuthToken:
        """签发策略/提示词转正预授权令牌（工艺 + 生产双签）。"""
        if subject not in EVOLUTION_SUBJECTS:
            raise ApprovalError(f"不支持的进化令牌主题: {subject}")
        if float(max_delta) <= 0:
            raise ApprovalError("进化令牌 max_delta 必须为正数")
        signer_set = frozenset(signers)
        missing = EVOLUTION_SIGNERS - signer_set
        if missing:
            raise ApprovalError(f"进化令牌双签缺少签认人: {sorted(missing)}")
        now = self.clock.now_ms()
        token = AuthToken(
            token_id=new_id("AUTH"),
            level="EVOLUTION",
            scope_dims=frozenset({slot_id}),
            max_delta={slot_id: float(max_delta)},
            signers=signer_set,
            issued_at_ms=now,
            expires_at_ms=now + ttl_ms,
            seam_id=None,
            note=note,
            subject=subject,
            slot_id=slot_id,
            candidate_id=candidate_id,
        )
        self._tokens[token.token_id] = token
        return token

    def get(self, token_id: str) -> AuthToken | None:
        return self._tokens.get(token_id)

    def revoke(self, token_id: str) -> None:
        self._tokens.pop(token_id, None)

    def all_tokens(self) -> list[AuthToken]:
        return list(self._tokens.values())
