"""源文档结构化数据资产（由 scripts/import_source_data.py 从上传文档抽取）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATA_FILES = {
    "p0_checklist": "p0_checklist.json",
    "rfi_records": "rfi_records.json",
    "gbz195_selfcheck": "gbz195_selfcheck.json",
    "sensor_profiles": "sensor_profiles.json",
}


def data_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "data"


def load_json(name: str) -> Any:
    filename = DATA_FILES.get(name, name)
    path = data_dir() / filename
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def sensor_profiles() -> list[dict[str, Any]]:
    return load_json("sensor_profiles")["series"]
