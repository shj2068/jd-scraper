"""SA-01 感知与同步（采集侧，规则流水线，1–10ms，L0 采集）。

职责：多通道时间对齐（PTP，跨通道偏差 ≤1ms）、起弧/稳态/收弧分段、
曲线特征提取、质量标记；对不可用数据做标记和降级提示，不参与决策。
唯一写者：焊缝档案的感知记录（字段级）。
"""
from __future__ import annotations

from typing import Any

import numpy as np

from ..bus.heartbeat import PTP_ALIGNMENT_LIMIT_MS
from ..core.ids import new_evidence_id
from .base import AgentResult, SubAgent

SIGNAL_LOSS_REJECT_RATIO = 0.20
LENS_TEMP_LIMIT_C = 65.0


def _arr(channels: dict, name: str) -> np.ndarray | None:
    raw = channels.get(name)
    if raw is None:
        return None
    try:
        a = np.asarray([float(x) for x in raw], dtype=float)
    except (TypeError, ValueError):
        return None
    return a if a.size else None


def _steady_slice(n: int) -> tuple[int, int]:
    if n <= 0:
        return 0, 0
    a = int(n * 0.1)
    b = int(n * 0.9)
    if b <= a:
        b = min(n, a + 1)
    return a, b


class SA01Perception(SubAgent):
    agent_id = "SA-01"
    name = "感知与同步"
    question = "流齐不齐、准不准"
    nominal_latency_ms = 8.0
    gpu_pct = 0.0
    uses_llm = False

    def _signal_loss_reject_ratio(self) -> float:
        return float(self.policy_value(
            "policy:SA-01:signal_loss_reject_ratio",
            SIGNAL_LOSS_REJECT_RATIO,
            min_value=0.10,
            max_value=0.30,
        ))

    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        obs = task_input["observation"]
        seam_id = obs["seam_id"]
        trace_key = ctx.get("trace_key", "")
        now = self.clock.now_ms()
        evidence_id = new_evidence_id()
        channels = obs.get("channels") or {}

        # 1) 时统对齐：跨通道偏差 ≤1ms（PTP）
        offsets = obs.get("channel_time_offsets_ms") or {}
        max_offset = max([abs(float(v)) for v in offsets.values()] or [0.0])
        clock_ok = max_offset <= PTP_ALIGNMENT_LIMIT_MS

        # 2) 起弧 / 稳态 / 收弧分段（各取 10% 过渡段，中间 80% 为稳态）
        arc_on = float(obs.get("arc_on_ms", 0.0))
        arc_off = float(obs.get("arc_off_ms", arc_on))
        duration = max(arc_off - arc_on, 0.0)
        steady_from = arc_on + 0.1 * duration
        steady_to = arc_off - 0.1 * duration

        keyhole = _arr(channels, "keyhole_depth_mm")
        steady_n = 0
        if keyhole is not None:
            a, b = _steady_slice(len(keyhole))
            kseg = keyhole[a:b]
            steady_n = int(kseg.size)
            k_mean = float(np.mean(kseg))
            k_std = float(np.std(kseg))
            drop_count = int(np.sum(kseg < 0.7 * k_mean)) if k_mean > 0 else 0
            closure_rate = float(drop_count / steady_n) if steady_n else 0.0
            keyhole_feats = {
                "keyhole_mean_mm": round(k_mean, 6),
                "keyhole_std_mm": round(k_std, 6),
                "keyhole_min_mm": round(float(np.min(kseg)), 6),
                "drop_count": drop_count,
                "closure_rate": round(closure_rate, 6),
                "sample_count": steady_n,
            }
        else:
            keyhole_feats = {
                "keyhole_mean_mm": None,
                "keyhole_std_mm": None,
                "keyhole_min_mm": None,
                "drop_count": 0,
                "closure_rate": 0.0,
                "sample_count": 0,
            }

        def _stat(name: str) -> tuple[float | None, float | None]:
            arr = _arr(channels, name)
            if arr is None or arr.size == 0:
                return None, None
            a, b = _steady_slice(len(arr))
            seg = arr[a:b] if b > a else arr
            return round(float(np.mean(seg)), 6), round(float(np.std(seg)), 6)

        spec_mean, spec_std = _stat("spectrum")
        vis_mean, vis_std = _stat("vision_width_mm")
        p_mean, p_std = _stat("power_kw")
        rl_mean, _ = _stat("return_light_w")
        gas_mean, _ = _stat("gas_flow_lpm")

        features: dict[str, Any] = {
            **keyhole_feats,
            "spectrum_mean": spec_mean,
            "spectrum_std": spec_std,
            "vision_width_mean_mm": vis_mean,
            "vision_width_std_mm": vis_std,
            "power_mean_kw": p_mean if p_mean is not None else (obs.get("params") or {}).get("power_kw"),
            "power_std_kw": p_std,
            "return_light_mean_w": rl_mean,
            "gas_flow_mean_lpm": gas_mean,
        }

        # 3) 质量标记与传感健康度（心跳是安全输入）
        fault_dict = obs.get("faults") or {}
        loss = float(obs.get("signal_loss_ratio", 0.0) or 0.0)
        signal_loss_threshold = self._signal_loss_reject_ratio()
        flags: list[str] = []
        penalty = 0.0
        if loss > signal_loss_threshold:
            flags.append("signal_loss")
        if not clock_ok:
            flags.append("clock_skew")
            penalty += 0.2
        if fault_dict.get("saturation"):
            flags.append("saturation")
            penalty += 0.25
        if fault_dict.get("occlusion"):
            flags.append("occlusion")
            penalty += 0.3
        if int(fault_dict.get("dropped_frames", 0) or 0) > 0:
            if "occlusion" not in flags:
                flags.append("dropped_frames")
            penalty += 0.2
        lens_temp = float(fault_dict.get("lens_temp_c", 42.0) or 42.0)
        if lens_temp > LENS_TEMP_LIMIT_C:
            flags.append("lens_overtemp")
            penalty += 0.2
        if keyhole is None:
            flags.append("no_signal")
        reject = ("signal_loss" in flags) or (keyhole is None)
        if reject:
            sensor_health = 0.0
        else:
            sensor_health = round(max(0.0, min(1.0, 1.0 - min(loss, 1.0) - penalty)), 6)

        quality = {
            "reject": reject,
            "flags": flags,
            "sensor_health": sensor_health,
            "signal_loss_ratio": loss,
            "clock_ok": clock_ok,
            "max_channel_offset_ms": max_offset,
        }
        self.note_task_evidence(ctx, "sa01", {
            "signal_loss_ratio": loss,
            "flags": list(flags),
            "reject": bool(reject),
            "sensor_health": sensor_health,
            "threshold": signal_loss_threshold,
        })

        context = {
            "seam_id": seam_id,
            "work_order": obs.get("work_order", ""),
            "serial_no": obs.get("serial_no", ""),
            "weld_seq": obs.get("weld_seq"),
            "material": obs.get("material"),
            "thickness_mm": obs.get("thickness_mm"),
            "joint_type": obs.get("joint_type"),
            "coating": obs.get("coating", "none"),
            "equipment_state": obs.get("equipment_state", "normal"),
            "equipment_code": obs.get("equipment_code", ""),
            "batch_id": obs.get("batch_id", ""),
            "params": dict(obs.get("params") or {}),
        }
        timestamps = {
            "arc_on_ms": arc_on,
            "arc_off_ms": arc_off,
            "aligned_ms": now,
            "max_offset_ms": max_offset,
            "clock_ok": clock_ok,
        }
        segments = {
            "start": [arc_on, steady_from],
            "steady": [steady_from, steady_to],
            "end": [steady_to, arc_off],
        }
        data = {
            "evidence_id": evidence_id,
            "contract_version": "internal.perception/1.0",
            "executed_at_ms": now,
            "context": context,
            "timestamps": timestamps,
            "segments": segments,
            "features": features,
            "quality": quality,
        }
        self.world.archive.append_perception(
            seam_id, data, writer="SA-01", evidence_id=evidence_id,
            contract_version="internal.perception/1.0", executed_at_ms=now,
            created_at_ms=now, trace_key=trace_key,
        )

        return AgentResult(
            outputs={
                "seam_id": seam_id,
                "evidence_id": evidence_id,
                "features": features,
                "quality": quality,
                "reject": reject,
                "sensor_health": sensor_health,
                "flags": flags,
                "context": context,
                "timestamps": timestamps,
                "segments": segments,
            }
        )
