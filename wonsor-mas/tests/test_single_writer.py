"""验收三：单一写者与只追加不改写（含并发写入压测）。"""
from __future__ import annotations

import copy
import threading

import pytest

from wonsor_mas.core.errors import (
    DuplicateRecordError,
    InvalidConclusionError,
    LabelMissingError,
    NoProcessCardError,
    SingleWriterViolation,
)
from wonsor_mas.governance.permissions import PermissionMatrix
from wonsor_mas.governance.trace import make_conclusion
from wonsor_mas.memory.experiment_library import ExperimentLibrary
from wonsor_mas.memory.failure_modes import FailureModeLibrary
from wonsor_mas.memory.model_repo import MAX_RETAINED_VERSIONS, ModelRepository
from wonsor_mas.memory.process_cards import ProcessCardRepository
from wonsor_mas.memory.weld_archive import WeldArchive


def _conclusion(producer="SA-02", evidence_id="EV-1"):
    return make_conclusion(
        {"verdict": "OK", "penetration_mm": 1.2},
        producer=producer, contract_version="weld.result/1.2",
        evidence_id=evidence_id, executed_at_ms=100.0, trace_key="S1|T1",
    )


# ------------------------------------------------------------------ 焊缝档案
def test_archive_single_writer_by_kind():
    archive = WeldArchive()
    rec = archive.append_perception(
        "S1", {"features": {"keyhole_mean_mm": 1.2}}, writer="SA-01",
        evidence_id="EV-P1", executed_at_ms=10.0,
    )
    assert rec.writer == "SA-01" and rec.kind == "perception"

    # 非唯一写者写感知 → 拒绝
    with pytest.raises(SingleWriterViolation):
        archive.append_perception("S1", {}, writer="SA-03",
                                  evidence_id="EV-X", executed_at_ms=11.0)
    # 判定只能由 SA-02 写
    archive.append_judgement("S1", _conclusion(), writer="SA-02")
    with pytest.raises(SingleWriterViolation):
        archive.append_judgement("S1", _conclusion(producer="SA-03"), writer="SA-03")
    # 金相回标只能由 SA-05 写
    archive.append_metallography("S1", {"depth_mm": 1.21}, writer="SA-05",
                                 evidence_id="EV-M1", executed_at_ms=20.0)
    with pytest.raises(SingleWriterViolation):
        archive.append_metallography("S1", {}, writer="SA-02",
                                     evidence_id="EV-M2", executed_at_ms=21.0)


def test_archive_invalid_conclusion_rejected():
    archive = WeldArchive()
    # 四要素不全（缺证据编号）→ 不得写入
    from wonsor_mas.governance.trace import Conclusion

    invalid = Conclusion(
        producer="SA-02", contract_version="weld.result/1.2", evidence_id="",
        executed_at_ms=1.0, trace_key="t", payload={"verdict": "OK"},
    )
    with pytest.raises(InvalidConclusionError):
        archive.append_judgement("S1", invalid)
    # 感知记录缺证据编号也拒绝写入
    with pytest.raises(InvalidConclusionError):
        archive.append_perception("S1", {}, writer="SA-01",
                                  evidence_id="", executed_at_ms=1.0)
    assert archive.count() == 0


def test_archive_append_only_no_update_delete_and_corrections():
    archive = WeldArchive()
    assert not hasattr(archive, "update") and not hasattr(archive, "delete")
    rec = archive.append_perception(
        "S1", {"context": {"equipment_code": "EQ-1"}}, writer="SA-01",
        evidence_id="EV-P1", executed_at_ms=10.0,
    )
    # 只追加纠正：原记录保留，投影反映纠正
    corr = archive.append_correction(
        writer="SA-01", target_record_id=rec.record_id,
        corrected_fields={"context.extra": 1}, reason="感知通道校时修正",
        evidence_id="EV-C1", executed_at_ms=12.0,
    )
    assert archive.count() == 2
    assert archive.get_record(rec.record_id).data == rec.data  # 原记录未被改写
    assert corr.correction_of == rec.record_id and corr.kind == "perception.correction"
    # 纠正必须写理由
    with pytest.raises(ValueError):
        archive.append_correction(writer="SA-01", target_record_id=rec.record_id,
                                  corrected_fields={}, reason="  ")
    # 不允许对纠正记录再次纠正
    with pytest.raises(ValueError):
        archive.append_correction(writer="SA-01", target_record_id=corr.record_id,
                                  corrected_fields={}, reason="二次纠正")
    # 读取返回副本，外部篡改不影响存储
    got = archive.get_record(rec.record_id)
    got.data["context"]["equipment_code"] = "TAMPERED"
    assert archive.get_record(rec.record_id).data["context"]["equipment_code"] == "EQ-1"


def test_archive_metadata_and_completeness():
    archive = WeldArchive()
    assert archive.retention == "≥3年"
    assert archive.writers  # 授权写者集合存在
    perc = {
        "timestamps": {"arc_on_ms": 0.0, "arc_off_ms": 400.0},
        "context": {"equipment_code": "EQ-1", "material": "aluminum",
                    "thickness_mm": 1.5, "params": {"power_kw": 3.0}},
        "features": {"keyhole_mean_mm": 1.2},
        "evidence_id": "EV-P1",
        "attribution": {"category": "parameter"},
    }
    archive.append_perception("S1", perc, writer="SA-01",
                              evidence_id="EV-P1", executed_at_ms=10.0)
    archive.append_judgement("S1", _conclusion(), writer="SA-02")
    comp = archive.field_completeness("S1")
    assert set(comp) == {
        "seam_id", "equipment_code", "timestamps", "material_thickness",
        "process_params", "curve_features", "verdict", "evidence_ref",
        "metallography_backfill", "disposition", "model_version", "attribution",
    }
    # 判定记录写入 verdict；其余关键字段齐全
    assert comp["seam_id"] and comp["verdict"] and comp["evidence_ref"]
    assert comp["material_thickness"] and comp["process_params"] and comp["curve_features"]


def test_archive_concurrent_appends_no_overwrite():
    archive = WeldArchive()
    n_threads, per_thread = 8, 25

    def worker(tid: int):
        for i in range(per_thread):
            sid = f"S-{tid}-{i}"
            archive.append_perception(
                sid, {"features": {"keyhole_mean_mm": 1.2}, "tid": tid, "i": i},
                writer="SA-01", evidence_id=f"EV-{tid}-{i}", executed_at_ms=float(i),
            )

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = n_threads * per_thread
    records = archive.records()
    assert archive.count() == total
    assert sorted(r.seq for r in records) == list(range(1, total + 1))
    assert len({r.record_id for r in records}) == total
    assert archive.count_seams() == total  # 每个 seam_id 一条，无覆盖写


# ------------------------------------------------------------------ 工艺卡（外部只读）
def test_process_cards_external_only_and_readonly_copies(system):
    cards = system.cards
    n = cards.count()
    assert n == 3
    # 任何子智能体都不得写工艺卡
    with pytest.raises(SingleWriterViolation):
        cards.import_card({}, writer="SA-05")
    card = cards.get_active("aluminum", 1.5, "butt")
    assert card["penetration_window_mm"] == [1.0, 1.8]
    # 读取为副本，外部修改不影响仓库
    card["baseline_params"]["power_kw"] = 99.0
    assert cards.get_active("aluminum", 1.5, "butt")["baseline_params"]["power_kw"] != 99.0
    with pytest.raises(NoProcessCardError):
        cards.get_active("titanium", 9.9, "butt")
    with pytest.raises(KeyError):
        cards.get("NOPE", "V1.0")
    # 缺字段的导入被拒
    with pytest.raises(ValueError):
        cards.import_card({"card_no": "X", "version": "V1"}, writer="EXTERNAL")


# ------------------------------------------------------------------ 失效模式库
def test_failure_mode_library_writers_and_append_only():
    lib = FailureModeLibrary()
    e = {"name": "未熔透（熔深不足）", "category": "parameter",
         "keywords": ["未熔透", "熔深不足"], "root_cause": "热输入不足",
         "countermeasure": "在窗口内提高功率或降低焊速", "clause_ref": "工艺卡 5.4"}
    rec = lib.add_entry(writer="SA-03", mode_code="FM-001", entry=e,
                        evidence_id="EV-FM-1", executed_at_ms=1.0)
    assert rec.kind == "entry"
    # 同类主键只追加不改写
    with pytest.raises(DuplicateRecordError):
        lib.add_entry(writer="SA-03", mode_code="FM-001", entry=e,
                      evidence_id="EV-FM-2", executed_at_ms=2.0)
    # 非授权写者
    with pytest.raises(SingleWriterViolation):
        lib.add_entry(writer="SA-04", mode_code="FM-002", entry={"name": "x"},
                      evidence_id="EV-FM-3", executed_at_ms=3.0)
    # SA-06 也是授权写者（知识沉淀）
    lib.add_entry(writer="SA-06", mode_code="FM-8D-1", entry={"name": "8D沉淀"},
                  evidence_id="EV-FM-4", executed_at_ms=4.0)
    # 检索命中关键词
    hits = lib.search("熔深不足")
    assert any(h["mode_code"] == "FM-001" for h in hits)
    # 纠正追加不覆盖原记录
    lib.append_correction(writer="SA-03", target_record_id=rec.record_id,
                          corrected_fields={"clause_ref": "工艺卡 5.5"},
                          reason="条款号更正", evidence_id="EV-FM-C", executed_at_ms=5.0)
    assert lib.count() == 3
    got = lib.get("FM-001")
    assert got["clause_ref"] == "工艺卡 5.5"
    assert len(got["corrections"]) == 1
    assert lib.get_record(rec.record_id).data["clause_ref"] == "工艺卡 5.4"


# ------------------------------------------------------------------ 试验库
def test_experiment_library_single_writer_and_four_tags():
    lib = ExperimentLibrary()
    tags = {"material": "aluminum", "thickness_mm": 1.5,
            "joint_type": "butt", "equipment_state": "normal"}
    ok = lib.submit(
        writer="SA-04", seam_id="S1", param_seq=0,
        params={"power_kw": 3.0, "speed_m_per_min": 3.0},
        result={"penetration_mm": 1.2, "verdict": "OK"},
        four_tags=tags, evidence_id="EV-1", executed_at_ms=10.0,
    )
    assert ok.kind == "sample" and lib.sample_count() == 1
    # 非 SA-04 → 拒绝
    with pytest.raises(SingleWriterViolation):
        lib.submit(writer="SA-03", seam_id="S2", param_seq=0, params={},
                   result={}, four_tags=tags, evidence_id="EV-2", executed_at_ms=11.0)
    # 缺四元标签 → 挂起不入库
    bad_tags = dict(tags)
    bad_tags.pop("equipment_state")
    with pytest.raises(LabelMissingError):
        lib.submit(writer="SA-04", seam_id="S3", param_seq=0, params={},
                   result={}, four_tags=bad_tags, evidence_id="EV-3", executed_at_ms=12.0)
    assert lib.pending_count() == 1 and lib.sample_count() == 1
    # 主键重复 → 只追加不改写
    with pytest.raises(DuplicateRecordError):
        lib.submit(writer="SA-04", seam_id="S1", param_seq=0,
                   params={"power_kw": 3.1, "speed_m_per_min": 3.0},
                   result={"penetration_mm": 1.35}, four_tags=tags,
                   evidence_id="EV-4", executed_at_ms=13.0)
    assert lib.sample_count() == 1


# ------------------------------------------------------------------ 模型仓库
def test_model_repo_writer_separation_and_retention():
    repo = ModelRepository()
    b1 = {"version": "M-1", "judgement": {"slope": 1.0}}
    repo.publish(b1, writer="SA-05")
    # 非 SA-05 不得发布
    with pytest.raises(SingleWriterViolation):
        repo.publish({"version": "M-X"}, writer="SA-08")
    with pytest.raises(SingleWriterViolation):
        repo.publish({"version": "M-Y"}, writer="SA-04")
    # 同版本禁止覆盖
    with pytest.raises(DuplicateRecordError):
        repo.publish(b1, writer="SA-05")
    # 版本生命周期决定权在 SA-08
    with pytest.raises(SingleWriterViolation):
        repo.activate("M-1", writer="SA-05")
    repo.activate("M-1", writer="SA-08", reason="bootstrap")
    assert repo.active_version() == "M-1" and repo.status("M-1") == "active"
    repo.publish({"version": "M-2", "judgement": {"slope": 1.01}}, writer="SA-05")
    assert repo.status("M-2") == "shadow"
    repo.activate("M-2", writer="SA-08")
    assert repo.status("M-1") == "retired" and repo.active_version() == "M-2"
    with pytest.raises(SingleWriterViolation):
        repo.rollback("M-1", writer="SA-05")
    repo.rollback("M-1", writer="SA-08", reason="回归")
    assert repo.active_version() == "M-1"
    with pytest.raises(KeyError):
        repo.activate("M-NOPE", writer="SA-08")

    # 保留最近 5 版：超出时淘汰最旧非现役版本（不物理删除）
    for i in range(3, 9):
        repo.publish({"version": f"M-{i}"}, writer="SA-05")
    retained = repo.retained_versions()
    assert len(retained) == MAX_RETAINED_VERSIONS == 5
    assert repo.status("M-1") == "active"
    assert "M-2" not in retained and repo.status("M-2") == "evicted"
    with pytest.raises(ValueError):
        repo.rollback("M-2", writer="SA-08")


# ------------------------------------------------------------------ 权限矩阵
def test_permission_matrix_spot_checks():
    pm = PermissionMatrix()
    # SA-05 在产线等级 L1–L3 绝无写入类能力
    for lv in ("L1", "L2", "L3"):
        caps = pm.capabilities("SA-05", lv)
        assert not (caps & {"write_within_limits", "suggest", "judge", "attribute"})
    assert "train" in pm.capabilities("SA-05", "L4")
    # 只有 SA-04 持有 write_within_limits，且仅 L2/L3
    holders = [a for a in pm.table if "write_within_limits" in pm.capabilities(a, "L2")]
    assert holders == ["SA-04"]
    assert "write_within_limits" not in pm.capabilities("SA-04", "L1")
    assert "write_within_limits" not in pm.capabilities("SA-04", "L4")
    # SA-03 任何等级都没有写入能力
    for lv in ("L0", "L1", "L2", "L3", "L4"):
        assert not (pm.capabilities("SA-03", lv) & {"write_within_limits", "suggest"})
    # SA-07 全等级可校验；SA-08 仅 L4 可做版本决定
    for lv in ("L0", "L1", "L2", "L3", "L4"):
        assert pm.allowed("SA-07", lv, "validate")
    assert pm.allowed("SA-08", "L4", "version_decision")
    assert not pm.allowed("SA-08", "L2", "version_decision")
    # 离线能力固定按 L4 校验
    assert pm.level_for_capability("train", "L1") == "L4"
    assert pm.level_for_capability("version_decision", "L0") == "L4"
    assert pm.level_for_capability("judge", "L2") == "L2"
