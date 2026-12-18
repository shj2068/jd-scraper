"""工艺卡与规范（共享资产 4）：主键 卡号 + 版本；外部导入只读；全部子智能体可读。"""
from __future__ import annotations

import copy
import threading
from typing import Any

from ..core.errors import NoProcessCardError, SingleWriterViolation


class ProcessCardRepository:
    def __init__(self):
        self._cards: dict[tuple[str, str], dict[str, Any]] = {}
        self._active: dict[tuple[str, float, str], tuple[str, str]] = {}
        self._lock = threading.RLock()

    def import_card(self, card: dict[str, Any], *, writer: str = "EXTERNAL") -> None:
        """工艺卡由外部系统（PLM/工艺文件）导入；任何子智能体都不得写入。"""
        if writer != "EXTERNAL":
            raise SingleWriterViolation(
                f"process_cards: {writer} 不得写入工艺卡（外部导入只读）"
            )
        required = (
            "card_no", "version", "material", "thickness_mm", "joint_type",
            "penetration_window_mm", "baseline_params", "param_windows",
        )
        missing = [k for k in required if k not in card]
        if missing:
            raise ValueError(f"工艺卡缺少字段: {missing}")
        key = (str(card["card_no"]), str(card["version"]))
        combo = (str(card["material"]), float(card["thickness_mm"]), str(card["joint_type"]))
        with self._lock:
            self._cards[key] = copy.deepcopy(card)
            self._active[combo] = key

    def get_active(self, material: str, thickness_mm: float, joint_type: str) -> dict[str, Any]:
        combo = (str(material), float(thickness_mm), str(joint_type))
        with self._lock:
            key = self._active.get(combo)
            if key is None:
                raise NoProcessCardError(
                    f"找不到工艺卡: material={material} thickness={thickness_mm} joint={joint_type}"
                )
            return copy.deepcopy(self._cards[key])

    def get(self, card_no: str, version: str) -> dict[str, Any]:
        with self._lock:
            if (card_no, version) not in self._cards:
                raise KeyError(f"工艺卡不存在: {card_no}@{version}")
            return copy.deepcopy(self._cards[(card_no, version)])

    def versions(self, card_no: str) -> list[str]:
        with self._lock:
            return [v for (c, v) in self._cards if c == card_no]

    def all_active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(self._cards[k]) for k in self._active.values()]

    def count(self) -> int:
        with self._lock:
            return len(self._cards)
