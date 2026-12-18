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

    def get(self, token_id: str) -> AuthToken | None:
        return self._tokens.get(token_id)

    def revoke(self, token_id: str) -> None:
        self._tokens.pop(token_id, None)

    def all_tokens(self) -> list[AuthToken]:
        return list(self._tokens.values())
