"""焊缝档案（共享资产 1）：主键 seam_id；写者 SA-01 / SA-02（字段级）；读者 SA-03/04/06/08；保留 ≥3 年。

档案核心 12 字段（合并评审版表 4-2）：
焊缝ID、设备编码、时间戳（起弧/收弧/判定/参数变更）、材料与板厚、工艺参数、
曲线特征、判定结果、证据指针、金相回标、处置记录、模型版本、归因标签。
"""
from __future__ import annotations

import copy
from typing import Any

from ..core.errors import InvalidConclusionError
from ..governance.trace import Conclusion, validate_conclusion
from .base import AppendOnlyStore, StoreRecord

CORE_ARCHIVE_FIELDS: tuple[str, ...] = (
    "seam_id",
    "equipment_code",
    "timestamps",
    "material_thickness",
    "process_params",
    "curve_features",
    "verdict",
    "evidence_ref",
    "metallography_backfill",
    "disposition",
    "model_version",
    "attribution",
)

KIND_PERCEPTION = "perception"
KIND_JUDGEMENT = "judgement"
KIND_METALLOGRAPHY = "metallography"


class WeldArchive(AppendOnlyStore):
    def __init__(self):
        super().__init__(
            "weld_archive",
            writers=("SA-01", "SA-02", "SA-05"),
            kind_writers={
                KIND_PERCEPTION: "SA-01",
                KIND_JUDGEMENT: "SA-02",
                KIND_METALLOGRAPHY: "SA-05",
            },
            retention="≥3年",
            description="焊缝档案：一条焊缝一条档案（只追加，纠错追加纠正记录）",
        )

    # -- 写入 --------------------------------------------------------------
    def append_perception(
        self,
        seam_id: str,
        data: dict[str, Any],
        *,
        writer: str = "SA-01",
        evidence_id: str,
        contract_version: str = "internal.perception/1.0",
        executed_at_ms: float,
        created_at_ms: float | None = None,
        trace_key: str | None = None,
    ) -> StoreRecord:
        if not evidence_id:
            raise InvalidConclusionError("感知记录缺少证据编号，不得写入档案")
        if executed_at_ms is None:
            raise InvalidConclusionError("感知记录缺少执行时刻，不得写入档案")
        return self._append(
            key=seam_id,
            kind=KIND_PERCEPTION,
            writer=writer,
            data=data,
            created_at_ms=float(created_at_ms if created_at_ms is not None else executed_at_ms),
            evidence_id=evidence_id,
            contract_version=contract_version,
            executed_at_ms=executed_at_ms,
            trace_key=trace_key,
        )

    def append_judgement(
        self,
        seam_id: str,
        conclusion: Conclusion,
        *,
        writer: str = "SA-02",
        created_at_ms: float | None = None,
    ) -> StoreRecord:
        """写入判定结论：四要素缺任一即视为无效结论，拒绝写入。"""
        validate_conclusion(conclusion)
        if conclusion.producer != writer:
            raise InvalidConclusionError(
                f"结论产出子体 {conclusion.producer!r} 与写者 {writer!r} 不一致"
            )
        data = {
            "conclusion": conclusion.to_dict(),
            **copy.deepcopy(conclusion.payload),
        }
        return self._append(
            key=seam_id,
            kind=KIND_JUDGEMENT,
            writer=writer,
            data=data,
            created_at_ms=float(created_at_ms if created_at_ms is not None else conclusion.executed_at_ms),
            evidence_id=conclusion.evidence_id,
            contract_version=conclusion.contract_version,
            executed_at_ms=conclusion.executed_at_ms,
            trace_key=conclusion.trace_key,
        )

    def append_metallography(
        self,
        seam_id: str,
        data: dict[str, Any],
        *,
        writer: str = "SA-05",
        evidence_id: str,
        executed_at_ms: float,
        contract_version: str = "internal.metallography/1.0",
        created_at_ms: float | None = None,
        trace_key: str | None = None,
    ) -> StoreRecord:
        return self._append(
            key=seam_id,
            kind=KIND_METALLOGRAPHY,
            writer=writer,
            data=data,
            created_at_ms=float(created_at_ms if created_at_ms is not None else executed_at_ms),
            evidence_id=evidence_id,
            contract_version=contract_version,
            executed_at_ms=executed_at_ms,
            trace_key=trace_key,
        )

    # -- 读 / 投影 ---------------------------------------------------------
    def project(self, seam_id: str) -> dict[str, Any]:
        records = [r for r in self.raw_records() if r.key == seam_id]
        project: dict[str, Any] = {
            "seam_id": seam_id,
            "perception": None,
            "judgement": None,
            "conclusion": None,
            "metallography": [],
            "corrections": [],
            "records": [],
        }
        for r in records:
            project["records"].append({
                "record_id": r.record_id, "seq": r.seq, "kind": r.kind, "writer": r.writer,
                "evidence_id": r.evidence_id, "contract_version": r.contract_version,
                "executed_at_ms": r.executed_at_ms,
            })
            if r.kind == KIND_PERCEPTION:
                project["perception"] = copy.deepcopy(r.data)
            elif r.kind == KIND_JUDGEMENT:
                project["judgement"] = copy.deepcopy(r.data)
                project["conclusion"] = copy.deepcopy(r.data.get("conclusion"))
            elif r.kind == KIND_METALLOGRAPHY:
                project["metallography"].append(copy.deepcopy(r.data))
            elif r.kind.endswith(".correction"):
                target_kind = r.data.get("target_kind")
                corrected = r.data.get("corrected_fields", {})
                if target_kind == KIND_PERCEPTION and project["perception"] is not None:
                    project["perception"].update(copy.deepcopy(corrected))
                elif target_kind == KIND_JUDGEMENT and project["judgement"] is not None:
                    project["judgement"].update(copy.deepcopy(corrected))
                    if "conclusion" in project["judgement"] and isinstance(
                        project["judgement"]["conclusion"], dict
                    ):
                        project["judgement"]["conclusion"].setdefault("payload", {}).update(
                            copy.deepcopy(corrected)
                        )
                elif target_kind == KIND_METALLOGRAPHY and project["metallography"]:
                    project["metallography"][-1].update(copy.deepcopy(corrected))
                project["corrections"].append({
                    "record_id": r.record_id,
                    "target_record_id": r.correction_of,
                    "target_kind": target_kind,
                    "corrected_fields": copy.deepcopy(corrected),
                    "reason": r.reason,
                    "writer": r.writer,
                    "seq": r.seq,
                })
        return project

    def seam_ids(self) -> list[str]:
        return self.keys()

    def count_seams(self) -> int:
        return len(self.keys())

    def judgement_conclusions(self) -> list[dict[str, Any]]:
        out = []
        for r in self.raw_records():
            if r.kind == KIND_JUDGEMENT:
                out.append({
                    "seam_id": r.key,
                    "record_id": r.record_id,
                    "conclusion": copy.deepcopy(r.data.get("conclusion")),
                    "payload": {k: copy.deepcopy(v) for k, v in r.data.items() if k != "conclusion"},
                })
        return out

    def field_completeness(self, seam_id: str, *, expect_backfill: bool = False) -> dict[str, bool]:
        p = self.project(seam_id)
        perc = p.get("perception") or {}
        ctx = perc.get("context") or {}
        judg = p.get("judgement") or {}
        features = perc.get("features") or {}
        params = ctx.get("params") or {}
        presence = {
            "seam_id": bool(p.get("seam_id")),
            "equipment_code": bool(ctx.get("equipment_code")),
            "timestamps": bool(perc.get("timestamps") or (p.get("conclusion") or {}).get("executed_at_ms") is not None),
            "material_thickness": bool(ctx.get("material")) and ctx.get("thickness_mm") is not None,
            "process_params": bool(params),
            "curve_features": bool(features),
            "verdict": bool(judg.get("verdict")),
            "evidence_ref": bool((p.get("conclusion") or {}).get("evidence_id") or perc.get("evidence_id")),
            "metallography_backfill": bool(p.get("metallography")) or (not expect_backfill and bool(judg.get("verdict"))),
            "disposition": bool(judg.get("disposition") or p.get("corrections")),
            "model_version": bool(judg.get("model_version") or (perc.get("context") or {}).get("model_version")),
            "attribution": bool(perc.get("attribution") or judg.get("attribution")),
        }
        return presence

    def search(self, filters: dict[str, Any] | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """多维检索；返回投影摘要列表。filters 支持 material/thickness_mm/joint_type/verdict/work_order/seam_id。"""
        filters = filters or {}
        results = []
        for seam_id in self.seam_ids():
            p = self.project(seam_id)
            perc = p.get("perception") or {}
            ctx = perc.get("context") or {}
            judg = p.get("judgement") or {}
            if filters.get("seam_id") and seam_id != filters["seam_id"]:
                continue
            if filters.get("work_order") and ctx.get("work_order") != filters["work_order"]:
                continue
            if filters.get("material") and ctx.get("material") != filters["material"]:
                continue
            if filters.get("joint_type") and ctx.get("joint_type") != filters["joint_type"]:
                continue
            if filters.get("thickness_mm") is not None and ctx.get("thickness_mm") != filters["thickness_mm"]:
                continue
            if filters.get("verdict") and judg.get("verdict") != filters["verdict"]:
                continue
            results.append({
                "seam_id": seam_id,
                "material": ctx.get("material"),
                "thickness_mm": ctx.get("thickness_mm"),
                "joint_type": ctx.get("joint_type"),
                "verdict": judg.get("verdict"),
                "penetration_mm": judg.get("penetration_mm"),
                "confidence": judg.get("confidence"),
                "bias_mm": judg.get("bias_mm"),
                "model_version": judg.get("model_version"),
                "features": copy.deepcopy(perc.get("features")),
                "params": copy.deepcopy(ctx.get("params")),
                "context": copy.deepcopy(ctx),
            })
            if limit is not None and len(results) >= limit:
                break
        return results
