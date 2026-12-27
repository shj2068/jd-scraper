"""工具目录：受控调用 + 调用者白名单 + 超时 + 预算计入 + 审计留痕（I-01..I-06）。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.errors import ToolPermissionDenied, ToolTimeoutError


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    purpose: str
    callers: frozenset
    permission: str  # "read" | "write"
    timeout_ms: float


@dataclass
class ToolResult:
    ok: bool
    data: Any = None
    error: str | None = None
    elapsed_ms: float = 0.0
    contract_version: str = "tool.invoke/2.0"
    tool_name: str = ""
    tool_version: str = ""


class ToolRegistry:
    def __init__(self, clock, audit_stream=None):
        self.clock = clock
        self.audit = audit_stream
        self._tools: dict[str, tuple[ToolSpec, Callable[[dict], tuple[Any, float]]]] = {}
        self._lock = threading.RLock()
        self.invocations: list[dict] = []

    def register(self, spec: ToolSpec, handler: Callable[[dict], tuple[Any, float]]) -> None:
        with self._lock:
            self._tools[spec.name] = (spec, handler)

    def spec(self, name: str) -> ToolSpec:
        return self._get(name)[0]

    def has(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return sorted(self._tools)

    def callers_of(self, name: str) -> frozenset:
        return self._get(name)[0].callers

    def _get(self, name: str):
        try:
            return self._tools[name]
        except KeyError:
            raise KeyError(f"未注册的工具: {name}") from None

    def invoke(
        self,
        tool_name: str,
        caller: str,
        args: dict | None = None,
        *,
        budget=None,
        trace_key: str = "",
        evidence_id: str = "",
        timeout_ms: float | None = None,
    ) -> ToolResult:
        spec, handler = self._get(tool_name)
        args = dict(args or {})
        if caller not in spec.callers:
            if self.audit is not None:
                self.audit.append(
                    actor=caller, action="tool.invoke.denied", trace_key=trace_key,
                    evidence_id=evidence_id, contract_version="tool.invoke/2.0",
                    executed_at_ms=self.clock.now_ms(),
                    detail={"tool_name": tool_name, "caller": caller, "reason": "caller_not_allowed"},
                )
            raise ToolPermissionDenied(f"{caller} 无权调用工具 {tool_name}（允许: {sorted(spec.callers)}）")

        if budget is not None:
            budget.charge_call("tool", note=tool_name)

        effective_timeout = float(timeout_ms if timeout_ms is not None else spec.timeout_ms)
        timed_out = False
        data: Any = None
        err: str | None = None
        elapsed = 0.0
        try:
            data, elapsed = handler(args)
            elapsed = float(elapsed)
        except ToolTimeoutError as exc:
            timed_out = True
            elapsed = effective_timeout + 1.0
            err = "timeout"
            data = {"timeout": True, "detail": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 工具内部错误（如写超时/总线离线）转为失败结果
            err = f"{type(exc).__name__}: {exc}"
            data = {"ok": False, "error": err}
        if not timed_out and err is None and elapsed > effective_timeout:
            timed_out = True
            err = "timeout"

        self.clock.advance(max(0.0, elapsed))
        ok = not timed_out and err is None and not (isinstance(data, dict) and data.get("ok") is False)
        if timed_out:
            ok = False
        result = ToolResult(
            ok=ok, data=data, error=err, elapsed_ms=elapsed,
            tool_name=spec.name, tool_version=spec.version,
        )
        record = {
            "tool_name": spec.name, "tool_version": spec.version, "caller": caller,
            "args": args, "ok": result.ok, "error": err, "elapsed_ms": elapsed,
            "trace_key": trace_key, "at_ms": self.clock.now_ms(),
        }
        with self._lock:
            self.invocations.append(record)
        if self.audit is not None:
            self.audit.append(
                actor=caller, action="tool.invoke", trace_key=trace_key,
                evidence_id=evidence_id, contract_version="tool.invoke/2.0",
                executed_at_ms=self.clock.now_ms(),
                detail={
                    "tool_name": spec.name, "tool_version": spec.version, "caller": caller,
                    "arguments": args, "timeout_ms": effective_timeout,
                    "ok": result.ok, "error": err, "elapsed_ms": elapsed,
                },
            )
        return result

    def invocations_for(self, tool_name: str) -> list[dict]:
        return [r for r in self.invocations if r["tool_name"] == tool_name]
