"""产线设备替身（PlantController）：参数写入、回读与故障注入（仅用于集成测试与演示）。"""
from __future__ import annotations

import threading
from typing import Any

from ..bus.app_bus import WriteOutcome
from ..tools.implementations import DEFAULT_BASELINE_PARAMS


class PlantController:
    def __init__(self, clock=None, params: dict[str, float] | None = None):
        self.clock = clock
        self.baseline = {k: float(v) for k, v in DEFAULT_BASELINE_PARAMS.items()}
        self.params = dict(self.baseline)
        if params:
            self.params.update({k: float(v) for k, v in params.items()})
        self.serving = True
        self.readback_unsupported = False
        self.mismatch_remaining = 0
        self.write_delay_ms = 20.0
        self.write_log: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def read_variable(self, name: str) -> Any:
        with self._lock:
            if name in self.params:
                return self.params[name]
            if name == "serving":
                return self.serving
            return None

    def read_params(self) -> dict[str, float]:
        with self._lock:
            return dict(self.params)

    def write_params(self, params: dict[str, float]) -> WriteOutcome:
        with self._lock:
            delay = float(self.write_delay_ms)
            if self.readback_unsupported:
                current = dict(self.params)
                self.write_log.append({"ok": False, "code": "UNSUPPORTED", "requested": dict(params)})
                return WriteOutcome(
                    ok=False, applied=current, readback=current, readback_ok=False,
                    readback_status_code="UNSUPPORTED", latency_ms=delay,
                    detail={"reason": "readback_unsupported"},
                )
            if self.mismatch_remaining > 0:
                self.mismatch_remaining -= 1
                requested = {k: float(v) for k, v in params.items()}
                current = dict(self.params)
                self.write_log.append({"ok": False, "code": "MISMATCH", "requested": requested})
                return WriteOutcome(
                    ok=False, applied=requested, readback=current, readback_ok=False,
                    readback_status_code="MISMATCH", latency_ms=delay,
                    detail={"reason": "readback_mismatch"},
                )
            for k, v in params.items():
                self.params[k] = float(v)
            applied = dict(self.params)
            self.write_log.append({"ok": True, "code": "OK", "params": applied})
            return WriteOutcome(
                ok=True, applied=applied, readback=dict(applied), readback_ok=True,
                readback_status_code="OK", latency_ms=delay, detail={},
            )
