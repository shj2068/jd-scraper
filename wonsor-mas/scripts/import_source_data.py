"""从上传的三份 xlsx 抽取结构化数据，生成 wonsor-mas/data/*.json 数据资产。

用法：
    python scripts/import_source_data.py [源目录]
源目录默认 D:/九通产品/新建文件夹。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DEFAULT_SRC = Path("D:/九通产品/新建文件夹")


def _clean(v):
    if v is None:
        return ""
    return str(v).strip()


def _load_sheet_rows(path: Path, sheet_name: str):
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[sheet_name]
    rows = []
    for row in ws.iter_rows(values_only=True):
        rows.append([_clean(c) for c in row])
    return rows


def parse_p0(path: Path) -> dict:
    rows = _load_sheet_rows(path, "P0接入清单")
    items = []
    header_idx = None
    for i, row in enumerate(rows):
        if row and row[0] == "序号":
            header_idx = i
            break
    if header_idx is None:
        raise ValueError("P0 接入清单表头未找到")
    for row in rows[header_idx + 1:]:
        if not row or not row[0].startswith("A-"):
            continue
        items.append({
            "id": row[0],
            "category": row[1],
            "name": row[2],
            "source_system": row[3],
            "interface": row[4],
            "sampling": row[5],
            "timebase": row[6],
            "purpose": row[7],
            "missing_consequence": row[8],
            "blocking_level": row[9],
            "owner": row[10],
            "status": row[11] or "未开始",
            "note": row[12],
        })
    exit_rows = _load_sheet_rows(path, "P0出口判定")
    criteria = []
    started = False
    for row in exit_rows:
        if row and row[0] == "序号":
            started = True
            continue
        if started and row and row[0] and row[0][0].isdigit():
            criteria.append({
                "no": int(row[0]),
                "name": row[1],
                "formula": row[2],
                "threshold": row[3],
                "measured": row[4],
                "conclusion": row[5],
            })
    return {
        "source": "P0数据接入最小清单_湾测双智能体_20261217.xlsx",
        "items": items,
        "exit_criteria": criteria,
    }


def parse_rfi(path: Path) -> dict:
    rows = _load_sheet_rows(path, "答复裁定记录")
    items = []
    for row in rows:
        if row and row[0].startswith("Q-"):
            items.append({
                "id": row[0],
                "group": row[1],
                "question": row[2],
                "expected_reply": row[3],
                "reply_summary": row[4],
                "evidence": row[5],
                "verdict": row[6] or "未回复",
                "reason": row[7],
                "fill_section": row[8],
                "blocking_stage": row[9],
                "owner": row[10],
                "deadline": row[11],
                "status": row[12] or "待回复",
                "revision_note": row[13],
            })
    return {
        "source": "RFI答复裁定记录_湾测双智能体_20261217.xlsx",
        "verdicts": ["采纳", "部分采纳", "不采纳", "未回复"],
        "statuses": ["待回复", "已回复", "已裁定", "已闭环"],
        "items": items,
    }


def parse_gbz(path: Path) -> dict:
    rows = _load_sheet_rows(path, "自查打分表")
    items = []
    started = False
    for row in rows:
        if row and row[0] == "序号":
            started = True
            continue
        if not started or not row or not row[0]:
            continue
        seq, clause, module, item, dimension, score, weight = (row + [""] * 7)[:7]
        if not item or not weight:
            continue
        try:
            weight_val = float(weight)
        except ValueError:
            continue
        is_supplement = clause.startswith("S") or clause == "补充项" or seq == "S"
        items.append({
            "seq": seq,
            "clause": clause,
            "module": module,
            "item": item,
            "dimension": dimension,
            "score": score,
            "weight": weight_val,
            "supplement": is_supplement,
        })
    return {
        "source": "GBZ195-2026_工业智能体自查打分表_20261217.xlsx",
        "items": items,
    }


def build_sensor_profiles() -> dict:
    return {
        "source": "湾测_激光焊接熔深在线监测系统_26410701.pdf",
        "series": [
            {
                "model": "RS-T8012",
                "type": "OCT 探头",
                "z_range_mm": 12.0,
                "z_resolution_um": 12.0,
                "sample_rate_max_khz": 250.0,
                "reference_wavelength_nm": [800, 900],
                "laser_power_supported_w": [50, 10000],
                "communication": ["TCP/IP", "IO"],
                "ip": "IP50",
                "functions": ["焊前轮廓定位", "离焦量测量", "焊中熔深测量", "焊后表面轮廓测量"],
            },
            {
                "model": "RS-T8008",
                "type": "OCT 探头",
                "z_range_mm": 8.0,
                "z_resolution_um": 8.0,
                "sample_rate_max_khz": 250.0,
                "reference_wavelength_nm": [800, 900],
                "laser_power_supported_w": [50, 10000],
                "communication": ["TCP/IP", "IO"],
                "ip": "IP50",
            },
            {
                "model": "RS-T8004",
                "type": "OCT 探头",
                "z_range_mm": 4.0,
                "z_resolution_um": 4.0,
                "sample_rate_max_khz": 250.0,
                "reference_wavelength_nm": [800, 900],
                "laser_power_supported_w": [50, 10000],
                "communication": ["TCP/IP", "IO"],
                "ip": "IP50",
            },
            {
                "model": "RS-C1020",
                "type": "多光谱传感器",
                "sample_rate_max_khz": 200.0,
                "spectral_range_nm": [350, 1800],
                "laser_wavelength_compat_nm": "1070±20",
                "feedback_latency": "百毫秒内",
                "seam_capacity": 240,
            },
            {
                "model": "RS-C1080",
                "type": "多光谱传感器",
                "sample_rate_max_khz": 800.0,
                "spectral_range_nm": [350, 1800],
                "laser_wavelength_compat_nm": "1070±20",
                "feedback_latency": "百毫秒内",
                "seam_capacity": 240,
            },
        ],
    }


def main(argv: list[str]) -> int:
    src = Path(argv[1]) if len(argv) > 1 else DEFAULT_SRC
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    p0 = parse_p0(src / "P0数据接入最小清单_湾测双智能体_20261217.xlsx")
    rfi = parse_rfi(src / "RFI答复裁定记录_湾测双智能体_20261217.xlsx")
    gbz = parse_gbz(src / "GBZ195-2026_工业智能体自查打分表_20261217.xlsx")
    sensors = build_sensor_profiles()

    for name, obj in [
        ("p0_checklist.json", p0),
        ("rfi_records.json", rfi),
        ("gbz195_selfcheck.json", gbz),
        ("sensor_profiles.json", sensors),
    ]:
        (DATA_DIR / name).write_text(
            json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"wrote {name}")

    blocking = [i for i in p0["items"] if i["blocking_level"] == "阻塞"]
    print(f"P0 items={len(p0['items'])} blocking={len(blocking)} exit_criteria={len(p0['exit_criteria'])}")
    print(f"RFI items={len(rfi['items'])} d0={sum(1 for i in rfi['items'] if i['blocking_stage'] == 'D0')}")
    print(f"GBZ items={len(gbz['items'])} supplements={sum(1 for i in gbz['items'] if i['supplement'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
