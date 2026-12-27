"""标识符生成与组合规则。

- seam_id = 工单号 # 产品序列号 # 焊缝序号
- trace_key = seam_id | task_id（统一链路快照键）
"""
from __future__ import annotations

import itertools
import threading
import uuid

_counter = itertools.count(1)
_lock = threading.Lock()


def make_seam_id(work_order: str, serial_no: str, weld_seq: int | str) -> str:
    return f"{work_order}#{serial_no}#{weld_seq}"


def split_seam_id(seam_id: str) -> tuple[str, str, str]:
    parts = seam_id.split("#")
    if len(parts) != 3:
        raise ValueError(f"seam_id 格式应为 工单#序列号#焊缝序号: {seam_id}")
    return parts[0], parts[1], parts[2]


def make_trace_key(seam_id: str | None, task_id: str) -> str:
    return f"{seam_id or 'NO-SEAM'}|{task_id}"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def new_task_id() -> str:
    return new_id("TASK")


def new_evidence_id() -> str:
    return new_id("EV")


def new_message_id() -> str:
    return new_id("MSG")


def new_record_id(prefix: str = "REC") -> str:
    return new_id(prefix)


def next_secret_number() -> int:
    with _lock:
        return next(_counter)
