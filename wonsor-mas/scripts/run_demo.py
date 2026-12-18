"""端到端演示脚本：驱动湾测多子智能体系统走通五类事件、三条红线与合规资产工具。

运行：
    PYTHONIOENCODING=utf-8 python scripts/run_demo.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wonsor_mas.agents.sa01_perception import SA01Perception  # noqa: E402
from wonsor_mas.compliance import gbz195, p0, rfi  # noqa: E402
from wonsor_mas.runtime import MASSystem  # noqa: E402
from wonsor_mas.runtime.bootstrap import default_bundle  # noqa: E402
from wonsor_mas.runtime.observation import make_observation  # noqa: E402


def _section(no: int, title: str) -> None:
    print(f"\n=== {no}. {title} ===")


def _show_task(task, *, fields: tuple[str, ...] = ()) -> None:
    if task is None:
        print("  （未生成任务）")
        return
    path = " → ".join(task.path) if task.path else "(空)"
    print(f"  task_id={task.task_id}  type={task.event_type}  status={task.status}  path={path}")
    result = task.result or {}
    for key in fields:
        if key in result:
            value = result[key]
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
            if len(text) > 220:
                text = text[:220] + " …"
            print(f"  {key}: {text}")
    if task.annotations:
        print("  annotations:", "；".join(task.annotations))


def _shadow_sample(system, seam_id: str) -> dict:
    obs = make_observation(seam_id=seam_id, keyhole_mean_mm=1.2)
    per = SA01Perception(system.world).handle({"observation": obs}, {"trace_key": "DEMO-CAL-SAMPLE"})
    return {
        "features": {**per.outputs["features"], "sensor_health": 1.0},
        "params": obs["params"], "thickness_mm": 1.5,
        "window_mm": [1.0, 1.8], "measured_mm": 1.2, "verdict": "OK",
    }


def main() -> int:
    print("########## 湾测多子智能体系统 端到端演示 ##########")
    system = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
    token = system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )

    _section(1, "合格缝（OK）：感知 → 判定 → 调参不动作")
    t = system.run_observation(seam_id="DEMO-OK-1", keyhole_mean_mm=1.2)
    _show_task(t, fields=("outcome", "reason", "verdict", "sa04_outcome"))

    _section(2, "未熔透 NG（L2 授权）：归因 → 调参 → 守门放行 → 写 PLC 回读 → 8D 闭环")
    t = system.run_observation(seam_id="DEMO-NG-1", keyhole_mean_mm=0.85, auth_token=token)
    _show_task(t, fields=("outcome", "reason", "sa04_outcome", "applied"))
    closure = [x for x in system.tasks() if x.event_type == "judgement.ng"]
    if closure:
        _show_task(closure[-1], fields=("outcome", "attribution_category", "knowledge_mode_code", "sampling_plan"))
    print("  产线当前参数:", json.dumps(system.plant.read_params(), ensure_ascii=False))

    _section(3, "下一道缝验证：verify.done 收敛确认")
    t = system.run_observation(seam_id="DEMO-OK-2", keyhole_mean_mm=1.2)
    _show_task(t, fields=("outcome", "reason"))
    verify = system.latest_message("verify.done")
    if verify is not None:
        print("  verify.done:", json.dumps(verify.payload, ensure_ascii=False, default=str))

    _section(4, "L1 无授权：仅生成调参建议并转人工确认队列（不写产线）")
    system_l1 = MASSystem(level="L1", seed_demo=True, auto_confirm=True, evolution_enabled=False)
    t = system_l1.run_observation(seam_id="DEMO-NG-L1", keyhole_mean_mm=0.85)
    _show_task(t, fields=("outcome", "reason", "sa04_outcome"))
    print("  L1 产线参数（应保持基线）:", json.dumps(system_l1.plant.read_params(), ensure_ascii=False))

    _section(5, "知识问答：有出处回答 / 不确定拒答")
    t = system.submit_knowledge_query("未熔透 熔深不足")
    _show_task(t, fields=("outcome", "answer", "citations"))
    t = system.submit_knowledge_query("外星人焊接")
    _show_task(t, fields=("outcome", "answer", "certain"))

    _section(6, "漂移告警：阈值调整建议")
    t = system.submit_drift_alert(metrics={"reject_rate": 0.2})
    _show_task(t, fields=("outcome", "alert", "rolled_back_to"))

    _section(7, "标定完成：版本决策进入灰度")
    sample = _shadow_sample(system, "DEMO-CAL-1")
    t = system.submit_calibration_done(
        calibration={
            "calibration_id": "DEMO-CAL-1", "material": "aluminum", "thickness_mm": 1.5,
            "joint_type": "butt", "sample_count": 320, "model_version": "M-20261217-02",
            "bias_mm": 0.0, "metrics": {"mae_mm": 0.08, "agreement": 0.94},
        },
        candidate_bundle=default_bundle(version="M-20261217-02", bias_mm=0.0),
        evaluation_samples=[sample],
    )
    _show_task(t, fields=("outcome", "candidate_version", "version_decision", "shadow"))

    _section(8, "三条红线：R-2 偏差冻结 / R-3 累计偏移人工复位")
    system_b = MASSystem(level="L2", seed_demo=True, auto_confirm=True, evolution_enabled=False)
    system_b.guardian.observe_result({"bias_mm": 0.2, "confidence": 0.95})
    print("  偏差 0.2mm 冻结:", system_b.guardian.is_frozen(), " 原因:", system_b.guardian.freeze_reason)
    system_b.guardian.manual_reset("张工", note="金相复核后人工复位")
    print("  人工复位后:", system_b.guardian.is_frozen())

    _section(9, "合规资产：P0 数据接入 / RFI 裁定 / GB/Z 195 自查")
    checklist = p0.load_checklist()
    print("  P0 清单:", p0.status_summary(checklist), " 阻塞项:", len(p0.blocking_items(checklist)),
          " 出口判据:", len(p0.exit_criteria(checklist)))
    gate = p0.evaluate({
        "archive_completeness": 0.96, "alignment_p95_ms": 0.5, "stratification_ratio": 1.0,
        "calibration_samples": 320, "experiment_pairs": 2000, "replay_reproduce_rate": 0.92,
        "blocking_completion": p0.blocking_completion(checklist), "break_link_ok": True,
    }, checklist=checklist)
    print("  P0 出口判定:", f"{gate['passed_count']}/{gate['total']}", " gate_passed:", gate["gate_passed"],
          " 阻塞完成率:", gate["blocking_completion"])
    print("  RFI 摘要:", rfi.summary(), " D0 闸门:", rfi.d0_gate()["passed"], " 未决 D0:", len(rfi.d0_gate()["unresolved"]))
    sc = gbz195.evaluate({})
    print("  GB/Z 195 自查: 条目", sc["items"], " 补充项", sc["supplement_items"],
          " 满分", sc["max_score"], " 当前得分率", sc["score_rate"], " 等级", sc["grade"])
    print("  免责声明:", sc["disclaimer"])

    _section(10, "系统快照（L2 主系统）")
    snap = system.snapshot()
    print(json.dumps(snap, ensure_ascii=False, indent=2, default=str))

    _section(11, "实时自我进化：反馈采集 → 阈值自动触发 → 影子评估 → 人工队列/令牌转正 → 自动回滚")
    evo = MASSystem(level="L2", seed_demo=True, auto_confirm=True)
    slot = "prompt:SA-06:knowledge_qa"
    print(
        "  自动触发开关:", "默认开启" if evo.evolution.auto_trigger else "关闭",
        " 默认自动转正:", evo.evolution.auto_promote,
    )
    for _ in range(30):
        evo.submit_knowledge_query("未熔透 熔深不足")
    analysis = evo.evolution.analyze([slot])[slot]
    print(
        f"  反馈采集: 任务反馈 {evo.evolution.feedback.count(kind='task')} 条，"
        f"槽位关联 {analysis['related_feedback']}/{analysis['threshold']}，ready={analysis['ready']}"
    )
    print(
        "  自动触发水位:",
        json.dumps(evo.evolution_status()["auto_trigger_watermarks"], ensure_ascii=False),
    )
    auto_audits = evo.audit.query(action="evolution.auto_triggered")
    if auto_audits:
        detail = auto_audits[-1].detail
        print(
            f"  自动触发: actor={auto_audits[-1].actor} slot={detail['slot_id']} "
            f"feedback={detail['feedback_count']}/{detail['threshold']} "
            f"candidates={detail['candidate_ids']} statuses={detail['statuses']}"
        )
    print("  现役版本:", evo.evolution.registry.active_version(slot))
    candidates = [
        evo.evolution.get_candidate(cid)
        for cid in evo.evolution.candidate_order
        if evo.evolution.candidates[cid].slot_id == slot
    ]
    cand = candidates[-1]
    cid = cand["candidate_id"]
    report = cand.get("eval_report") or {}
    print(
        f"  自动提案: 候选 {cid} guard={cand['guard']['reason']}，"
        f"方案={cand['proposed_content']}"
    )
    print(
        f"  影子评估: passed={report.get('passed')} status={cand['status']} "
        f"hard_failures={report.get('hard_failures')} annotation={report.get('annotation', '')}"
    )
    print("  离线预算:", json.dumps(report.get("budget", {}), ensure_ascii=False))
    queued = evo.promote_evolution(cid)
    print(
        f"  无令牌转正: decision={queued['decision']} queue={queued['queue']} "
        f"detail={queued['detail']}"
    )
    tok = evo.grant_evolution_token(
        slot, 1.0, ("process", "production"),
        subject="prompt", candidate_id=cid, ttl_ms=1_000_000_000.0,
    )
    promoted = evo.promote_evolution(cid, token=tok)
    print(
        f"  持令牌转正: decision={promoted['decision']} mode={promoted['mode']} "
        f"{promoted['from_version']} → {promoted['to_version']}"
    )
    print("  转正后现役版本:", evo.evolution.registry.active_version(slot))
    qa = evo.submit_knowledge_query("未熔透 熔深不足")
    call = [c for c in evo.llm.calls if c["task"] == "knowledge_qa"][-1]
    print(
        f"  在线只读新版本: task={qa.task_id} status={qa.status} "
        f"prompt_version={call['prompt_version']} template_hash={call['template_hash'][:12]}…"
    )
    rolled = evo.evolution_guard({"primary_metric_drop": 0.05})
    print(
        f"  指标恶化自动回滚: decision={rolled['decision']} triggers={rolled['triggers']} "
        f"reason={rolled['reason']}"
    )
    print("  回滚后现役版本:", evo.evolution.registry.active_version(slot))
    print(
        "  审计完整性:", evo.audit.verify_integrity(),
        " 自进化审计条数:", len(evo.audit.query(action_prefix="evolution.")),
    )
    print("\n演示结束。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
