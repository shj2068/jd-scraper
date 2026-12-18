"""焊接物理量：线能量 E 与归一化热输入 J（物理一致性校验的先验）。

- 线能量 E = P / v，单位 J/mm；P(kW)=1000 J/s，v(m/min)=1000/60 mm/s
  → E = 60 * P / v  (J/mm)
- 归一化热输入 J = E / δ = 60 * P / (v * δ)  (J/mm²)，δ 为板厚(mm)
"""
from __future__ import annotations

from typing import Any


def line_energy_j_per_mm(power_kw: float, speed_m_per_min: float) -> float:
    if power_kw <= 0:
        raise ValueError("power_kw 必须为正")
    if speed_m_per_min <= 0:
        raise ValueError("speed_m_per_min 必须为正")
    return 60.0 * float(power_kw) / float(speed_m_per_min)


def normalized_heat_input(power_kw: float, speed_m_per_min: float, thickness_mm: float) -> float:
    if thickness_mm <= 0:
        raise ValueError("thickness_mm 必须为正")
    return line_energy_j_per_mm(power_kw, speed_m_per_min) / float(thickness_mm)


def heat_input_pair(params: dict[str, Any], thickness_mm: float) -> dict[str, float]:
    p = float(params["power_kw"])
    v = float(params["speed_m_per_min"])
    e = line_energy_j_per_mm(p, v)
    j = normalized_heat_input(p, v, thickness_mm)
    return {"E": round(e, 6), "J": round(j, 6)}
