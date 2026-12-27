"""自进化持久化存储：JSONL 追加日志 + SHA-256 哈希链 + 原子快照 + 报告落盘。

默认 directory=None 为纯内存模式（不写任何文件）。指定目录后：
- events.jsonl：逐条追加，每条带 seq / prev_hash / hash，形成可校验哈希链；
- snapshot.json：原子写（临时文件 + os.replace），保存最新完整状态；
- reports/<candidate_id>.json：影子评估报告。

启动时先校验事件链；若发现篡改则标记 disabled 并拒绝使用持久化状态，
不覆盖损坏文件（由进化引擎审计 evolution.store.tampered）。
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

from .schema import canonical_hash, canonical_json

GENESIS_HASH = "0" * 64


def _safe_name(name: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(name))
    return cleaned or "candidate"


class EvolutionStore:
    def __init__(self, directory: str | Path | None = None, clock=None):
        self.clock = clock
        self.directory: Path | None = Path(directory) if directory is not None else None
        self.events_path: Path | None = None
        self.snapshot_path: Path | None = None
        self.reports_dir: Path | None = None
        self.disabled: bool = False
        self.tampered_reason: str = ""
        self._chain: list[dict] = []
        self._lock = threading.Lock()
        if self.directory is not None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.events_path = self.directory / "events.jsonl"
            self.snapshot_path = self.directory / "snapshot.json"
            self.reports_dir = self.directory / "reports"
            self.reports_dir.mkdir(parents=True, exist_ok=True)

    @property
    def has_persistence(self) -> bool:
        return self.directory is not None

    # ------------------------------------------------------------------ 读取与校验
    @staticmethod
    def _event_hash(prev_hash: str, body: dict) -> str:
        return canonical_hash({"prev": prev_hash, "body": body})

    def _read_chain(self) -> tuple[list[dict], str]:
        if self.events_path is None or not self.events_path.exists():
            return [], ""
        chain: list[dict] = []
        prev = GENESIS_HASH
        try:
            lines = self.events_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            return [], f"events_read_error:{exc}"
        for idx, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                return [], f"events_json_error:line={idx}:{exc}"
            body = {
                "seq": rec.get("seq"),
                "event_type": rec.get("event_type"),
                "payload": rec.get("payload"),
                "at_ms": rec.get("at_ms"),
            }
            expected_seq = len(chain) + 1
            if rec.get("seq") != expected_seq:
                return [], f"events_seq_mismatch:line={idx}:{rec.get('seq')}!={expected_seq}"
            if rec.get("prev_hash") != prev:
                return [], f"events_prev_hash_mismatch:line={idx}"
            expected_hash = self._event_hash(prev, body)
            if rec.get("hash") != expected_hash:
                return [], f"events_hash_mismatch:line={idx}"
            chain.append(rec)
            prev = rec["hash"]
        return chain, ""

    def _read_snapshot(self) -> dict | None:
        if self.snapshot_path is None or not self.snapshot_path.exists():
            return None
        try:
            return json.loads(self.snapshot_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def inspect(self) -> dict:
        """校验已有持久化状态；返回 tampered / events / snapshot。"""
        if not self.has_persistence:
            return {"tampered": False, "error": "", "events": [], "snapshot": None}
        chain, error = self._read_chain()
        if error:
            self.disabled = True
            self.tampered_reason = error
            return {"tampered": True, "error": error, "events": [], "snapshot": None}
        snapshot = self._read_snapshot()
        with self._lock:
            self._chain = chain
        return {"tampered": False, "error": "", "events": copy.deepcopy(chain), "snapshot": snapshot}

    def verify_integrity(self) -> bool:
        if not self.has_persistence:
            return True
        _, error = self._read_chain()
        return error == ""

    # ------------------------------------------------------------------ 追加与落盘
    def append_event(self, event_type: str, payload: dict, at_ms: float | None = None) -> dict | None:
        if self.directory is not None and self.disabled:
            return None
        if at_ms is None:
            at_ms = self.clock.now_ms() if self.clock is not None else 0.0
        with self._lock:
            seq = len(self._chain) + 1
            prev = self._chain[-1]["hash"] if self._chain else GENESIS_HASH
            body = {
                "seq": seq,
                "event_type": str(event_type),
                "payload": copy.deepcopy(payload),
                "at_ms": float(at_ms),
            }
            rec = {
                **body,
                "prev_hash": prev,
                "hash": self._event_hash(prev, body),
            }
            if self.events_path is not None:
                try:
                    with self.events_path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True, default=str) + "\n")
                        fh.flush()
                        os.fsync(fh.fileno())
                except OSError:
                    return None
            self._chain.append(copy.deepcopy(rec))
            return copy.deepcopy(rec)

    def events(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._chain)

    def event_count(self) -> int:
        with self._lock:
            return len(self._chain)

    def _atomic_write_json(self, path: Path, data: Any) -> bool:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True, default=str),
                encoding="utf-8",
            )
            os.replace(tmp, path)
            return True
        except OSError:
            return False

    def write_snapshot(self, state: dict) -> bool:
        if self.snapshot_path is None or self.disabled:
            return False
        with self._lock:
            seq = len(self._chain)
        payload = {
            "seq": seq,
            "written_at_ms": self.clock.now_ms() if self.clock is not None else 0.0,
            "state": copy.deepcopy(state),
            "chain_tip": self._chain[-1]["hash"] if self._chain else GENESIS_HASH,
            "state_hash": canonical_hash(state),
        }
        return self._atomic_write_json(self.snapshot_path, payload)

    def write_report(self, candidate_id: str, report: dict) -> bool:
        if self.reports_dir is None or self.disabled:
            return False
        path = self.reports_dir / f"{_safe_name(candidate_id)}.json"
        return self._atomic_write_json(path, report)

    def snapshot_seq(self, snapshot: dict | None) -> int:
        if not snapshot:
            return 0
        try:
            return int(snapshot.get("seq", 0))
        except (TypeError, ValueError):
            return 0
