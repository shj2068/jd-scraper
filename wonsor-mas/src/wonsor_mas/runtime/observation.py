"""观测数据工厂：构造一条焊缝的多通道采样观测（供 SA-01 感知与同步消费）。

几何口径：熔深预测 ≈ 0.99 * keyhole_mean + 0.02（mm）；默认 1.5mm 铝板 butt 焊缝窗口 [1.0, 1.8]。
- keyhole_mean_mm=1.2 → 合格（OK）；
- keyhole_mean_mm=0.85 → 低于下限（NG）；
- keyhole_mean_mm=0.97（小 std）→ 贴近边界（SUSPECT）。
"""
from __future__ import annotations

from typing import Any

import numpy as np

from ..core.ids import make_seam_id
from ..tools.implementations import DEFAULT_BASELINE_PARAMS

CHANNELS = (
    "keyhole_depth_mm", "spectrum", "vision_width_mm",
    "power_kw", "return_light_w", "gas_flow_lpm",
)


def default_offsets() -> dict[str, float]:
    return {c: 0.0 for c in CHANNELS}


def default_faults() -> dict[str, Any]:
    return {"saturation": False, "occlusion": False, "dropped_frames": 0, "lens_temp_c": 42.0}


def make_observation(
    *,
    seam_id: str | None = None,
    work_order: str = "WO-2026-001",
    serial_no: str = "SN-0001",
    weld_seq: int = 1,
    material: str = "aluminum",
    thickness_mm: float = 1.5,
    joint_type: str = "butt",
    coating: str = "none",
    equipment_state: str = "normal",
    equipment_code: str = "WS-LASER-01",
    batch_id: str = "B-001",
    params: dict[str, float] | None = None,
    keyhole_mean_mm: float = 1.2,
    keyhole_std_mm: float = 0.04,
    n_samples: int = 80,
    signal_loss_ratio: float = 0.0,
    channel_time_offsets_ms: dict[str, float] | None = None,
    faults: dict[str, Any] | None = None,
    arc_on_ms: float = 0.0,
    arc_off_ms: float = 400.0,
    missing_keyhole: bool = False,
    seed: int = 0,
) -> dict[str, Any]:
    if seam_id is None:
        seam_id = make_seam_id(work_order, serial_no, weld_seq)
    p = {k: float(v) for k, v in (params or DEFAULT_BASELINE_PARAMS).items()}
    rng = np.random.default_rng(seed)
    n = max(4, int(n_samples))
    channels: dict[str, list[float]] = {}
    if not missing_keyhole:
        depth = np.clip(rng.normal(keyhole_mean_mm, keyhole_std_mm, n), 0.05, None)
        channels["keyhole_depth_mm"] = [round(float(x), 4) for x in depth]
    channels["spectrum"] = [round(float(x), 3) for x in rng.normal(2500.0, 15.0, n)]
    channels["vision_width_mm"] = [round(float(x), 4) for x in rng.normal(1.15, 0.01, n)]
    channels["power_kw"] = [round(float(x), 4) for x in rng.normal(p.get("power_kw", 3.0), 0.02, n)]
    channels["return_light_w"] = [round(float(x), 3) for x in rng.normal(35.0, 1.5, n)]
    channels["gas_flow_lpm"] = [round(float(x), 3) for x in rng.normal(p.get("gas_flow_lpm", 18.0), 0.2, n)]
    offsets = default_offsets()
    if channel_time_offsets_ms:
        offsets.update({k: float(v) for k, v in channel_time_offsets_ms.items()})
    fault_state = default_faults()
    if faults:
        fault_state.update(faults)
    return {
        "seam_id": seam_id,
        "work_order": work_order,
        "serial_no": serial_no,
        "weld_seq": weld_seq,
        "material": material,
        "thickness_mm": thickness_mm,
        "joint_type": joint_type,
        "coating": coating,
        "equipment_state": equipment_state,
        "equipment_code": equipment_code,
        "batch_id": batch_id,
        "params": p,
        "channels": channels,
        "channel_time_offsets_ms": offsets,
        "arc_on_ms": arc_on_ms,
        "arc_off_ms": arc_off_ms,
        "signal_loss_ratio": float(signal_loss_ratio),
        "faults": fault_state,
    }
