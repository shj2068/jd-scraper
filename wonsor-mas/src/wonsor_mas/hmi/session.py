"""HMI 会话：承载实时状态、白名单动作分发、SSE 订阅与演示产线模拟线程。

所有人工操作都经 HmiSession.dispatch 转调受控入口（MASSystem / ApprovalService /
Guardian / EvolutionEngine），不直接改写共享记忆或产线；会话内线程安全，任何失败
返回 {ok: false, error} 且不静默吞错。
"""
from __future__ import annotations

import math
import queue
import threading
from typing import Any

from ..agents.sa01_perception import SA01Perception
from ..core.errors import ApprovalError, BusUnavailableError
from ..governance.auth import EVOLUTION_SIGNERS, REQUIRED_SIGNERS
from ..governance.permissions import LEVELS
from ..runtime.bootstrap import default_bundle
from ..runtime.observation import make_observation
from ..runtime.system import AGENT_IDS, MASSystem, TaskRecord
from .state import _clean, build_state

SIM_PATTERN: tuple[float, ...] = (
    1.20, 1.20, 1.21, 1.19, 0.85, 1.20, 1.20, 0.97, 1.20, 1.22,
)
SIM_ACTIONS = frozenset({"sim.start", "sim.stop", "sim.step", "sim.set_interval"})
MIN_INTERVAL_MS = 10.0
MAX_INTERVAL_MS = 600_000.0


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"参数 {name} 必须是数字")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"参数 {name} 必须是数字") from None
    if not math.isfinite(num):
        raise ValueError(f"参数 {name} 必须是有限数字")
    return num


def _require_number(payload: dict[str, Any], key: str, *, default: Any = None,
                    min_value: float | None = None,
                    max_value: float | None = None) -> float:
    if key not in payload or payload[key] is None:
        if default is None:
            raise ValueError(f"缺少参数: {key}")
        raw: Any = default
    else:
        raw = payload[key]
    num = _finite_number(raw, key)
    if min_value is not None and num < min_value:
        raise ValueError(f"参数 {key} 不能小于 {min_value}")
    if max_value is not None and num > max_value:
        raise ValueError(f"参数 {key} 不能大于 {max_value}")
    return num


def _require_bool(payload: dict[str, Any], key: str, *, default: bool | None = None) -> bool:
    raw = payload.get(key, default)
    if not isinstance(raw, bool):
        raise ValueError(f"参数 {key} 必须是布尔值")
    return raw


def _require_text(payload: dict[str, Any], key: str, *, required: bool = True) -> str:
    raw = payload.get(key)
    text = "" if raw is None else str(raw).strip()
    if required and not text:
        raise ValueError(f"参数 {key} 不能为空")
    return text


class HmiSession:
    def __init__(
        self,
        system: MASSystem | None = None,
        *,
        sim_interval_ms: float = 1000.0,
        auto_start_sim: bool = False,
    ):
        if system is None:
            system = MASSystem(auto_confirm=False)
        self.system = system
        self._lock = threading.RLock()
        self._revision = 0
        self._subscribers: list[queue.Queue] = []
        self._closed = False
        self._sim_interval_ms = self._clamp_interval(sim_interval_ms)
        self._sim_running = False
        self._sim_stop = threading.Event()
        self._sim_thread: threading.Thread | None = None
        self._sim_ticks = 0
        self._sim_seams = 0
        self._sim_seq = 0
        self._seam_seq = 0
        self._cal_seq = 0
        self._cal_id_seq = 0
        self._last_error = ""
        self._tick_log: list[dict[str, Any]] = []
        if auto_start_sim:
            self.start_sim()

    # ------------------------------------------------------------------ 基础属性
    @staticmethod
    def _clamp_interval(value: Any) -> float:
        num = _finite_number(value, "interval_ms")
        return max(MIN_INTERVAL_MS, min(MAX_INTERVAL_MS, num))

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def _session_meta_locked(self) -> dict[str, Any]:
        return {
            "sim_running": bool(self._sim_running),
            "sim_interval_ms": self._sim_interval_ms,
            "sim_ticks": self._sim_ticks,
            "sim_seams": self._sim_seams,
            "last_error": self._last_error,
            "closed": self._closed,
        }

    def _state_locked(self) -> dict[str, Any]:
        return build_state(
            self.system, revision=self._revision,
            session_meta=self._session_meta_locked(),
        )

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self._state_locked()

    # ------------------------------------------------------------------ 订阅与关闭
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=8)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
            else:
                self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def _notify_locked(self) -> None:
        rev = self._revision
        for q in list(self._subscribers):
            try:
                q.put_nowait(rev)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(rev)
                except Exception:  # noqa: BLE001
                    pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._sim_running = False
            self._sim_stop.set()
            for q in list(self._subscribers):
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    pass
                except Exception:  # noqa: BLE001
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(None)
                    except Exception:  # noqa: BLE001
                        pass
            self._subscribers.clear()
            thread = self._sim_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    # ------------------------------------------------------------------ 动作分发
    def dispatch(self, action: Any, payload: Any = None) -> dict[str, Any]:
        if not isinstance(action, str) or not action.strip():
            return self._error("", "action 必须是非空字符串", "ValidationError")
        action = action.strip()
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return self._error(action, "payload 必须是对象", "ValidationError")
        try:
            if action in SIM_ACTIONS:
                return self._dispatch_sim(action, payload)
            with self._lock:
                if self._closed:
                    raise RuntimeError("HMI 会话已关闭")
                handler = getattr(self, "_do_" + action.replace(".", "_"), None)
                if handler is None:
                    raise ValueError(f"不支持的动作: {action}")
                result = handler(payload)
                self._revision += 1
                self._notify_locked()
                st = self._state_locked()
                return {
                    "ok": True,
                    "action": action,
                    "result": _clean(result),
                    "revision": self._revision,
                    "state": st,
                }
        except Exception as exc:  # noqa: BLE001 - 统一返回结构化错误
            return self._error(action, str(exc), type(exc).__name__)

    def _error(self, action: str, message: str, error_type: str) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": False,
                "action": action,
                "error": message or error_type,
                "error_type": error_type,
                "revision": self._revision,
            }

    # ------------------------------------------------------------------ 模拟批次
    def _dispatch_sim(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "sim.start":
            interval = payload.get("interval_ms")
            if interval is not None:
                interval = self._clamp_interval(interval)
            result = self.start_sim(interval_ms=interval)
        elif action == "sim.stop":
            result = self.stop_sim()
        elif action == "sim.set_interval":
            if "interval_ms" not in payload:
                raise ValueError("缺少参数: interval_ms")
            result = self.set_sim_interval(self._clamp_interval(payload["interval_ms"]))
        else:  # sim.step
            stepped = self.step()
            st = self.state()
            return {
                "ok": True,
                "action": action,
                "result": stepped["result"],
                "revision": stepped["revision"],
                "state": st,
            }
        with self._lock:
            return {
                "ok": True,
                "action": action,
                "result": _clean(result),
                "revision": self._revision,
                "state": self._state_locked(),
            }

    def start_sim(self, *, interval_ms: float | None = None) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise RuntimeError("HMI 会话已关闭")
            if interval_ms is not None:
                self._sim_interval_ms = self._clamp_interval(interval_ms)
            if (self._sim_running and self._sim_thread is not None
                    and self._sim_thread.is_alive()):
                return {"running": True, "interval_ms": self._sim_interval_ms}
            self._sim_stop = threading.Event()
            self._sim_running = True
            thread = threading.Thread(
                target=self._sim_loop, args=(self._sim_stop,),
                name="wonsor-hmi-sim", daemon=True,
            )
            self._sim_thread = thread
            self._revision += 1
            self._notify_locked()
        thread.start()
        return {"running": True, "interval_ms": self._sim_interval_ms}

    def stop_sim(self) -> dict[str, Any]:
        with self._lock:
            thread = self._sim_thread
            was_running = self._sim_running
            self._sim_running = False
            self._sim_stop.set()
            if was_running:
                self._revision += 1
                self._notify_locked()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            if self._sim_thread is thread:
                self._sim_thread = None
        return {"running": False}

    def set_sim_interval(self, interval_ms: float) -> dict[str, Any]:
        with self._lock:
            self._sim_interval_ms = self._clamp_interval(interval_ms)
            self._revision += 1
            self._notify_locked()
            return {"running": bool(self._sim_running), "interval_ms": self._sim_interval_ms}

    def _sim_loop(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            if self._closed:
                break
            with self._lock:
                if not self._sim_running or self._closed:
                    break
            self._auto_step()
            with self._lock:
                interval_ms = self._sim_interval_ms
            if stop_event.wait(interval_ms / 1000.0):
                break

    def _auto_step(self) -> None:
        with self._lock:
            if self._closed or not self._sim_running:
                return
            try:
                self._sim_step_locked()
                self._last_error = ""
            except Exception as exc:  # noqa: BLE001 - 模拟线程不得崩溃，错误可观测
                self._last_error = f"{type(exc).__name__}: {exc}"
            self._revision += 1
            self._notify_locked()

    def step(self) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise RuntimeError("HMI 会话已关闭")
            result = self._sim_step_locked()
            self._last_error = ""
            self._revision += 1
            self._notify_locked()
            return {
                "ok": True,
                "action": "sim.step",
                "result": _clean(result),
                "revision": self._revision,
            }

    def _sim_step_locked(self) -> dict[str, Any]:
        mean = SIM_PATTERN[self._sim_ticks % len(SIM_PATTERN)]
        self._sim_ticks += 1
        self._sim_seq += 1
        seam_id = f"SIM-{self._sim_seq:04d}"
        result = self._run_observation_locked(
            seam_id=seam_id, keyhole_mean_mm=mean, keyhole_std_mm=0.04,
            signal_loss_ratio=0.0, use_token=True,
        )
        self._sim_seams += 1
        return result

    # ------------------------------------------------------------------ 任务与观测辅助
    def _task_result(self, task: TaskRecord) -> dict[str, Any]:
        r = task.result or {}
        alert = r.get("alert") if isinstance(r.get("alert"), dict) else None
        return {
            "task_id": task.task_id,
            "event_type": task.event_type,
            "task_type": task.task_type,
            "status": task.status,
            "seam_id": task.seam_id,
            "trace_key": task.trace_key,
            "outcome": r.get("outcome"),
            "verdict": r.get("verdict"),
            "reason": r.get("reason"),
            "sa04_outcome": r.get("sa04_outcome"),
            "path": list(task.path),
            "degraded": bool(task.degraded),
            "annotations": list(task.annotations)[-6:],
            "alert": _clean(alert),
            "severity": alert.get("severity") if alert else None,
            "recommendation": r.get("recommendation"),
            "rolled_back_to": r.get("rolled_back_to"),
            "candidate_version": r.get("candidate_version"),
            "version_decision": _clean(r.get("version_decision")),
            "sampling_plan": _clean(r.get("sampling_plan")),
            "attribution_category": r.get("attribution_category"),
            "certain": r.get("certain"),
            "answer": r.get("answer"),
            "citations": _clean(r.get("citations")),
            "query": r.get("query"),
            "requester": r.get("requester"),
        }

    def _active_param_token_locked(self) -> Any:
        approvals = self.system.approvals
        now = float(self.system.clock.now_ms())
        tokens = [
            t for t in approvals.all_tokens()
            if (getattr(t, "subject", "param") or "param") == "param"
            and now < float(getattr(t, "expires_at_ms", 0.0) or 0.0)
        ]
        tokens.sort(key=lambda t: float(getattr(t, "issued_at_ms", 0.0) or 0.0), reverse=True)
        return tokens[0] if tokens else None

    def _existing_seam_ids_locked(self) -> set[str]:
        try:
            return set(self.system.archive.seam_ids())
        except Exception:  # noqa: BLE001
            return set()

    def _next_seam_id_locked(self, prefix: str = "HMI") -> str:
        existing = self._existing_seam_ids_locked()
        while True:
            self._seam_seq += 1
            candidate = f"{prefix}-{self._seam_seq:04d}"
            if candidate not in existing:
                return candidate

    def _run_observation_locked(self, *, seam_id: str, keyhole_mean_mm: float,
                                keyhole_std_mm: float = 0.04,
                                signal_loss_ratio: float = 0.0,
                                use_token: bool = True) -> dict[str, Any]:
        params = self.system.plant.read_params()
        token = self._active_param_token_locked() if use_token else None
        task = self.system.run_observation(
            seam_id=seam_id, keyhole_mean_mm=keyhole_mean_mm,
            keyhole_std_mm=keyhole_std_mm, signal_loss_ratio=signal_loss_ratio,
            params=params, auth_token=token,
        )
        if task is None:
            raise BusUnavailableError("事件总线离线，观察事件已留在缓冲中")
        return self._task_result(task)

    def _evolution_engine_locked(self) -> Any:
        engine = self.system.evolution_engine
        if engine is None:
            raise RuntimeError("自进化未启用（evolution_enabled=False）")
        return engine

    # ------------------------------------------------------------------ 动作实现
    def _do_observation_submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        mean = _require_number(payload, "keyhole_mean_mm", min_value=0.01, max_value=50.0)
        std = _require_number(payload, "keyhole_std_mm", default=0.04, min_value=0.0, max_value=10.0)
        loss = _require_number(payload, "signal_loss_ratio", default=0.0, min_value=0.0, max_value=1.0)
        use_token = _require_bool(payload, "use_token", default=True)
        seam_id = _require_text(payload, "seam_id", required=False)
        if seam_id:
            if seam_id in self._existing_seam_ids_locked():
                raise ValueError(f"焊缝编号已存在: {seam_id}")
        else:
            seam_id = self._next_seam_id_locked("HMI")
        return self._run_observation_locked(
            seam_id=seam_id, keyhole_mean_mm=mean, keyhole_std_mm=std,
            signal_loss_ratio=loss, use_token=use_token,
        )

    def _do_task_confirm(self, payload: dict[str, Any]) -> dict[str, Any]:
        task_id = _require_text(payload, "task_id")
        approver = _require_text(payload, "approver")
        note = _require_text(payload, "note", required=False)
        task = self.system.confirm_pending_task(task_id, approver=approver, note=note)
        return self._task_result(task)

    def _do_token_grant(self, payload: dict[str, Any]) -> dict[str, Any]:
        level = str(payload.get("level") or "L2").strip().upper()
        if level not in ("L2", "L3"):
            raise ValueError("授权等级仅支持 L2/L3")
        signers_raw = payload.get("signers")
        if not isinstance(signers_raw, (list, tuple, set)):
            raise ApprovalError("双签签认人必须是列表（process_engineer/shift_confirm 或 process/production）")
        signers = sorted({str(s).strip() for s in signers_raw if str(s).strip()})
        required = REQUIRED_SIGNERS[level]
        missing = sorted(required - set(signers))
        if missing:
            raise ApprovalError(
                f"{level} 双签缺少签认人: {missing}（需要 {sorted(required)}）"
            )
        raw_changes = payload.get("changes") if payload.get("changes") is not None else payload.get("dims")
        if raw_changes is None:
            changes = {"power_kw": 0.1, "speed_m_per_min": 0.1}
        else:
            if not isinstance(raw_changes, dict) or not raw_changes:
                raise ValueError("changes 必须是非空对象")
            changes = {}
            for key, raw in raw_changes.items():
                val = _finite_number(raw, f"changes.{key}")
                if val <= 0:
                    raise ValueError(f"changes.{key} 必须大于 0")
                changes[str(key)] = val
        ttl = _require_number(payload, "ttl_ms", default=600_000.0, min_value=1.0, max_value=1e12)
        note = _require_text(payload, "note", required=False)
        token = self.system.grant_token(
            level, changes, signers, ttl_ms=ttl, note=note,
        )
        return {
            "token_id": token.token_id,
            "level": token.level,
            "scope_dims": sorted(token.scope_dims),
            "max_delta": _clean(token.max_delta),
            "signers": sorted(token.signers),
            "expires_at_ms": token.expires_at_ms,
        }

    def _do_token_revoke(self, payload: dict[str, Any]) -> dict[str, Any]:
        token_id = _require_text(payload, "token_id")
        approvals = self.system.approvals
        if approvals.get(token_id) is None:
            raise ValueError("令牌不存在或已撤销")
        approvals.revoke(token_id)
        return {"token_id": token_id, "revoked": True}

    def _do_reset_freeze(self, payload: dict[str, Any]) -> dict[str, Any]:
        approver = _require_text(payload, "approver")
        note = _require_text(payload, "note", required=False)
        self.system.manual_reset(approver, note)
        return {"frozen": self.system.guardian.is_frozen(), "approver": approver}

    def _do_knowledge_ask(self, payload: dict[str, Any]) -> dict[str, Any]:
        query = _require_text(payload, "query")
        requester = _require_text(payload, "requester", required=False) or "operator"
        task = self.system.submit_knowledge_query(query, requester=requester)
        if task is None:
            raise BusUnavailableError("事件总线离线，问答事件已留在缓冲中")
        return self._task_result(task)

    def _do_drift_alert(self, payload: dict[str, Any]) -> dict[str, Any]:
        alert = payload.get("alert")
        metrics = payload.get("metrics")
        if alert is not None:
            if not isinstance(alert, dict) or not alert:
                raise ValueError("alert 必须是非空对象")
            task = self.system.submit_drift_alert(alert=dict(alert))
        elif metrics is not None:
            if not isinstance(metrics, dict) or not metrics:
                raise ValueError("metrics 必须是非空对象")
            task = self.system.submit_drift_alert(metrics=dict(metrics))
        else:
            raise ValueError("需要提供 metrics 或 alert")
        if task is None:
            raise BusUnavailableError("事件总线离线，漂移告警已留在缓冲中")
        return self._task_result(task)

    def _do_calibration_submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        mae = _require_number(payload, "mae_mm", default=0.08, min_value=0.0, max_value=10.0)
        agreement = _require_number(payload, "agreement", default=0.94, min_value=0.0, max_value=1.0)
        sample_count = int(_require_number(
            payload, "sample_count", default=320.0, min_value=1.0, max_value=1_000_000.0,
        ))
        version = _require_text(payload, "version", required=False)
        existing = set(self.system.models.all_versions())
        if version:
            if version in existing:
                raise ValueError(f"模型版本已存在: {version}")
        else:
            while True:
                self._cal_seq += 1
                candidate = f"M-HMI-{self._cal_seq:02d}"
                if candidate not in existing:
                    version = candidate
                    break
        self._cal_id_seq += 1
        calibration_id = f"CAL-HMI-{self._cal_id_seq:02d}"
        bundle = default_bundle(version=version)
        calibration = {
            "calibration_id": calibration_id,
            "material": "aluminum",
            "thickness_mm": 1.5,
            "joint_type": "butt",
            "sample_count": sample_count,
            "metrics": {"mae_mm": mae, "agreement": agreement},
        }
        obs = make_observation(seam_id=f"{calibration_id}-S1", keyhole_mean_mm=1.2)
        per = SA01Perception(self.system.world).handle(
            {"observation": obs}, {"trace_key": f"HMI-CAL-{calibration_id}"},
        )
        features = dict(per.outputs.get("features") or {})
        features["sensor_health"] = 1.0
        sample = {
            "features": features,
            "params": obs["params"],
            "thickness_mm": 1.5,
            "window_mm": [1.0, 1.8],
            "measured_mm": 1.2,
            "verdict": "OK",
        }
        task = self.system.submit_calibration_done(
            calibration, bundle, evaluation_samples=[sample],
        )
        if task is None:
            raise BusUnavailableError("事件总线离线，标定事件已留在缓冲中")
        return self._task_result(task)

    def _do_evolve_feedback_demo(self, payload: dict[str, Any]) -> dict[str, Any]:
        engine = self._evolution_engine_locked()
        count = int(_require_number(
            payload, "count", default=30.0, min_value=1.0, max_value=200.0,
        ))
        for _ in range(count):
            task = self.system.submit_knowledge_query("未熔透 熔深不足", requester="hmi-demo")
            if task is None:
                raise BusUnavailableError("事件总线离线，演示反馈已中断")
        return {
            "count": count,
            "feedback_count": engine.feedback.count(),
            "candidates_total": len(engine.candidates),
        }

    def _do_evolve_tick(self, payload: dict[str, Any]) -> dict[str, Any]:
        engine = self._evolution_engine_locked()
        slots = payload.get("slots")
        if slots is not None:
            if isinstance(slots, str):
                slots = [slots]
            if (not isinstance(slots, (list, tuple)) or not slots
                    or not all(isinstance(s, str) and s.strip() for s in slots)):
                raise ValueError("slots 必须是非空字符串列表")
            slots = [s.strip() for s in slots]
        results = engine.tick(slots)
        return {"count": len(results), "results": _clean(results)}

    def _do_evolve_evaluate(self, payload: dict[str, Any]) -> dict[str, Any]:
        engine = self._evolution_engine_locked()
        candidate_id = _require_text(payload, "candidate_id")
        res = engine.evaluate_candidate(candidate_id)
        return {
            "candidate_id": candidate_id,
            "passed": res.get("passed"),
            "annotation": res.get("annotation"),
            "hard_failures": _clean(res.get("hard_failures") or []),
            "budget": _clean(res.get("budget")),
        }

    def _do_evolve_promote(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._evolution_engine_locked()
        candidate_id = _require_text(payload, "candidate_id")
        approvers = payload.get("approvers")
        if approvers is None or approvers == []:
            return self.system.promote_evolution(candidate_id)
        if not isinstance(approvers, (list, tuple, set)):
            raise ApprovalError("签认人必须是列表")
        appr = sorted({str(a).strip() for a in approvers if str(a).strip()})
        missing = sorted(EVOLUTION_SIGNERS - set(appr))
        if missing:
            raise ApprovalError(
                f"进化转正双签不完整，缺少签认人: {missing}（需要 {sorted(EVOLUTION_SIGNERS)}）"
            )
        return self.system.promote_evolution(candidate_id, approvers=appr)

    def _do_evolve_rollback(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._evolution_engine_locked()
        approver = _require_text(payload, "approver")
        reason = _require_text(payload, "reason", required=False) or "hmi_manual_rollback"
        slot_id = _require_text(payload, "slot_id", required=False) or None
        to_version = _require_text(payload, "to_version", required=False) or None
        return self.system.rollback_evolution(
            slot_id, to_version=to_version, reason=reason, approver=approver,
        )

    def _do_evolve_guard(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._evolution_engine_locked()
        metrics = payload.get("metrics")
        if metrics is None:
            metrics = {}
        if not isinstance(metrics, dict):
            raise ValueError("metrics 必须是对象")
        slot_id = _require_text(payload, "slot_id", required=False) or None
        reason = _require_text(payload, "reason", required=False)
        return self.system.evolution_guard(dict(metrics), slot_id=slot_id, reason=reason)

    def _do_evolve_auto_trigger(self, payload: dict[str, Any]) -> dict[str, Any]:
        engine = self._evolution_engine_locked()
        enabled = _require_bool(payload, "enabled")
        self.system.set_auto_trigger(enabled)
        return {"auto_trigger": bool(engine.auto_trigger)}

    def _do_level_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        level = str(payload.get("level") or "").strip().upper()
        if level not in LEVELS:
            raise ValueError(f"未知权限等级: {level or '(空)'}")
        previous = self.system.world.level
        self.system.set_level(level)
        if level != previous:
            self.system.audit.append(
                "HMI", "hmi.level.set", executed_at_ms=self.system.clock.now_ms(),
                detail={"from": previous, "to": level},
            )
        return {"level": level, "previous": previous}

    def _do_auto_confirm_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        enabled = _require_bool(payload, "enabled")
        previous = bool(self.system.orchestrator.auto_confirm)
        self.system.set_auto_confirm(enabled)
        if enabled != previous:
            self.system.audit.append(
                "HMI", "hmi.auto_confirm.set", executed_at_ms=self.system.clock.now_ms(),
                detail={"from": previous, "to": enabled},
            )
        return {"auto_confirm": enabled, "previous": previous}

    def _do_agent_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(payload.get("agent_id") or "").strip().upper()
        if agent_id not in AGENT_IDS:
            raise ValueError(f"未知子智能体: {agent_id or '(空)'}")
        enabled = _require_bool(payload, "enabled")
        previous = agent_id not in self.system.orchestrator.disabled_agents
        if enabled:
            self.system.enable_agent(agent_id)
        else:
            self.system.disable_agent(agent_id)
        if enabled != previous:
            self.system.audit.append(
                "HMI", "hmi.agent.set", executed_at_ms=self.system.clock.now_ms(),
                detail={"agent_id": agent_id, "enabled": enabled, "previous": previous},
            )
        return {"agent_id": agent_id, "enabled": enabled, "previous": previous}
