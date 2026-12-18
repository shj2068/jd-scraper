"""pytest 公共夹具：系统装配（L2/L1）、授权令牌工厂与标准观测参数。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wonsor_mas.runtime import MASSystem  # noqa: E402


@pytest.fixture
def make_system():
    def _make(level: str = "L2", **kwargs) -> MASSystem:
        return MASSystem(level=level, **kwargs)

    return _make


@pytest.fixture
def system(make_system):
    return make_system("L2")


@pytest.fixture
def system_l1(make_system):
    return make_system("L1")


@pytest.fixture
def token_factory():
    def _grant(system, *, level: str = "L2", seam_id=None, changes=None,
               signers=("process_engineer", "shift_confirm")):
        ch = {"power_kw": 0.1, "speed_m_per_min": 0.1} if changes is None else changes
        return system.grant_token(level, ch, list(signers), seam_id=seam_id)

    return _grant


@pytest.fixture
def ok_obs():
    """合格缝标准观测：熔深 1.2mm，波动 0.04mm（工艺窗口 1.0–1.8mm）。"""
    return {"keyhole_mean_mm": 1.2, "keyhole_std_mm": 0.04}


@pytest.fixture
def ng_obs():
    """未熔透 NG 标准观测：熔深 0.85mm（低于窗口下限 1.0mm）。"""
    return {"keyhole_mean_mm": 0.85, "keyhole_std_mm": 0.04}
