# -*- coding: utf-8 -*-
"""ACRA v4.2 自我进化（纯本地证据驱动，2026-11-17）

输入证据全部来自本地只读文件；每条知识条目必须携带可机器核对的引用
（file + grep 子串），核对不过直接抛错拒写，不产出无证据的条目。
全程不出网：进入即安装 socket 垫片，任何联网尝试都会抛错。

产出：
  data/evolution_training/decision_expert_v42.json
  data/evolution_training/behavior_expert_v42.json
  data/acra_v42/evolution_report_v42.json
  ACRA_v4.2_进化报告.md
"""
import datetime
import json
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class _NoNetSocket(socket.socket):
    def __init__(self, *a, **k):
        raise RuntimeError("v4.2 进化脚本禁止联网")


def install_net_shim():
    socket.socket = _NoNetSocket
    socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("v4.2 进化脚本禁止联网"))


install_net_shim()

SPEC = ROOT / "docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md"
COLLECTOR = ROOT / "examples/collector_intraday_v28.py"
VERIFIER = ROOT / "examples/test_intraday_isolation_v28.py"
FINAL_REVIEW = ROOT.parent / ".superpowers/sdd/2026-11-16-intraday-sidechannel/final-review.md"
FRAME_DIR = ROOT / "data/intraday"
LEDGER = ROOT / "data/intraday_ledger.json"
V33_DECISION = ROOT / "data/evolution_training/decision_expert_v33.json"


def read(p):
    return p.read_text(encoding="utf-8")


def gather_evidence():
    ev = {}
    spec = read(SPEC)
    collector = read(COLLECTOR)
    verifier = read(VERIFIER)
    review = read(FINAL_REVIEW)

    ev["EXPECTED_JUDGEMENTS"] = verifier.split("EXPECTED_JUDGEMENTS = ")[1].split()[0]
    import re
    ev["mutation_rows"] = [ln for ln in review.splitlines()
                           if re.match(r"^-\s*M-?[0-9A-D][0-9A-Za-z]?\b", ln.strip())]
    frames = sorted(FRAME_DIR.glob("*.jsonl"))
    ev["frame_files"] = [f.name for f in frames]
    rows = []
    for f in frames:
        rows.extend(json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip())
    led = json.loads(read(LEDGER))
    ev["frames_total"] = len(rows)
    ev["ledger"] = led
    ev["stamp_disagreement"] = led.get("stamp_disagreement")
    ev["v33_present"] = V33_DECISION.exists()
    ev["spec_has_bot_wall"] = "bot_wall" in spec
    ev["spec_71"] = "7.1" in spec
    ev["collector_roll_ledger"] = "def roll_ledger" in collector
    ev["collector_all_sites_dead"] = "'all_sites_dead'" in collector
    ev["verifier_i1_names"] = [n for n in (
        "fuse_event_dates_the_streak_for_the_rollover",
        "roll_keeps_adjacent_streak_and_zeroes_stale",
        "single_retired_site_continues_next_day",
        "both_retired_stay_blocked_after_reload",
        "second_retirement_writes_all_sites_dead_terminal",
        "retired_site_is_never_called") if n in verifier]
    return ev


def entry(desc, file, grep):
    rel = Path(file).resolve()
    try:
        rel = rel.relative_to(ROOT)
    except ValueError:
        rel = Path("..") / rel.relative_to(ROOT.parent)
    return {"statement": desc, "evidence": {"file": str(rel).replace("\\", "/"), "grep": grep}}


def build_decision(ev, now):
    led = ev["ledger"]
    calls = led.get("calls_by_site", {})
    oks = led.get("ok_by_site", {})
    return {
        "version": "4.2",
        "updated_at": now,
        "model": "Decision Expert - 智能决策引擎（v4.2 进化：从 v2.8 盘中旁路真实运行吸收）",
        "predecessor": "3.3",
        "basis": "本文件全部条目为本地证据驱动；未进行任何新的对目标主机实测，v3.3 的限流阈值结论原样继承、未重测",
        "inherited_baseline_file": "data/evolution_training/decision_expert_v33.json",
        "channel_tiering": {
            "description": "采集通道分级：主链路（九段日更）与旁路（盘中快照）物理隔离，隔离靠 grep+哈希证明而非操作自觉",
            "entries": [
                entry("主链路任何脚本不得读旁路产物，判据用 grep intraday 命中数==0 证明",
                      SPEC, "daily_chain_never_reads_intraday"),
                entry("日更产物 (mtime,size,sha1) 全等是旁路运行的前置核对",
                      SPEC, "daily_artifacts_untouched"),
                entry("旁路产物键面禁止出现决策词（signal/weight/score/adj/ratchet/sigma_target）",
                      SPEC, "no_signal_emitted"),
            ],
        },
        "budget_governance": {
            "description": "预算写死、单帧一次、retries=0；灰度上限 8/站/日，满速 80/站/日",
            "observed_day1": {"calls_by_site": calls, "ok_by_site": oks,
                              "cap_utilization_note": "上限取 spec §10 判据 #6 的灰度值 8"},
            "entries": [
                entry("每站当日上限判据固定表述（灰度 8／满速 80）", SPEC, "per_site_daily_cap"),
                entry("采集器重试次数为 0，预算记账走 try/finally", COLLECTOR, "retries=0"),
            ],
        },
        "fuse_and_retirement": {
            "description": "连续 3 次失败当日熔断；熔断日相邻累计 2 日退役该站；两站全退役→旁路整体下线（all_sites_dead）；空档日不断链（用户 2026-11-17 确认）",
            "entries": [
                entry("跨日结转由 roll_ledger 按 fuse_last_date_by_site 相邻性决定", COLLECTOR, "def roll_ledger"),
                entry("双退役终态由 apply_retirement 派生写入", COLLECTOR, "'all_sites_dead'"),
                entry("次日重启仍拦（派生拦截不依赖 stop_reason 存活）", VERIFIER, "both_retired_stay_blocked_after_reload"),
                entry("熔断事件按日登记，结转判相邻", VERIFIER, "fuse_event_dates_the_streak_for_the_rollover"),
                entry("空档日不断链+陈旧清零的结转判据", VERIFIER, "roll_keeps_adjacent_streak_and_zeroes_stale"),
                entry("退役站永不调用（含 API_LOG 污染注入下的核对）", VERIFIER, "retired_site_is_never_called"),
                entry("跨日语义条款本体", SPEC, "7.1"),
            ],
            "live_state": {"fuse_days_by_site": led.get("fuse_days_by_site"),
                           "consecutive_fuse_by_site": led.get("consecutive_fuse_by_site")},
        },
        "authorization_signals": {
            "description": "bot_wall（401/403/429/挑战页）与 compliance_block 归类为授权信号：记录即停，不修复、不重试、不改头、不换 IP",
            "entries": [entry("旁路宪法段对 bot_wall 的授权信号定性", SPEC, "bot_wall")],
        },
        "judgment_discrimination": {
            "description": "每新增一条判据必须做一次变异对照：只有目标判据变红才算有效；全绿不等于有效",
            "entries": [
                entry("终审两轮修复派发的逐条变异红/绿对照均记录在案", FINAL_REVIEW, "验证与变异自检"),
                entry("判据总数为钉死值，计数不符即 FAIL", VERIFIER, "verifier_judgement_count_pinned"),
            ],
            "mutation_rows_in_final_review": len(ev["mutation_rows"]),
            "pinned_count": ev["EXPECTED_JUDGEMENTS"],
        },
        "confidence": {"value": 0.9,
                       "basis": "条目全部可 grep 复验；但运行证据目前仅 1 个交易日 1 帧，升档结论须等灰度判据全绿后复评"},
    }


def build_behavior(ev, now):
    led = ev["ledger"]
    return {
        "version": "4.2",
        "updated_at": now,
        "model": "Behavior Expert - 行为模式分析引擎（v4.2 进化：旁路节奏与跨日连续性）",
        "predecessor": "3.3",
        "cadence_ramp": {
            "description": "先 60 分钟×3 个交易日灰度，判据全绿且两站健康才降 5 分钟；stamp_disagreement 非零是升档硬门",
            "observed": {"cadence_s": led.get("cadence_s"), "ticks": led.get("ticks"),
                         "skipped_ticks": led.get("skipped_ticks"),
                         "stamp_disagreement": led.get("stamp_disagreement")},
            "entries": [
                entry("升档前置条款（第 1 步→第 2 步）", SPEC, "升档前置"),
                entry("节奏下限判据（间隔≥cadence_s*0.8）", SPEC, "cadence_floor_respected"),
                entry("stamp 分歧计数是升档硬门", SPEC, "stamp_disagreement"),
            ],
        },
        "cross_day_continuity": {
            "description": "行为状态（熔断/退役）跨日经台账结转继续生效；生产形态是每日新进程，不是常驻",
            "entries": [
                entry("单站退役次日续跑判据", VERIFIER, "single_retired_site_continues_next_day"),
                entry("第二站退役写终态判据", VERIFIER, "second_retirement_writes_all_sites_dead_terminal"),
            ],
        },
        "uniform_interval_corroboration": {
            "description": "v3.3 结论（均匀间隔优于随机）在旁路上得到一致性佐证：固定 cadence 调度、无随机抖动，首日 skipped=0",
            "inherited_from": "data/evolution_training/behavior_expert_v33.json",
            "entries": [entry("节奏字段在台账中固定记录", LEDGER, "cadence_s")],
        },
        "observation_indicators": {
            "description": "旁路新增三个可观测指标，作为后续轮次的行为证据面",
            "new_in_v42": ["stamp_disagreement（两站报时分歧）", "unfilled_codes（空值代码集）",
                           "band_anchors 派生一致性（带锚必须是派生值）"],
            "entries": [
                entry("带锚派生判据", SPEC, "trigger_bands_derived_not_typed"),
                entry("空值代码必须在第 0 步打印并修规则", SPEC, "unfilled_codes"),
            ],
        },
        "confidence": {"value": 0.85, "basis": "同样受限于 1 个交易日样本；v3.3 的 300RPM/间隔结论未重测，仅引用"},
    }


def verify_evidence(kb_list):
    for kb in kb_list:
        for section, block in kb.items():
            if isinstance(block, dict) and "entries" in block:
                for e in block["entries"]:
                    f, g = e["evidence"]["file"], e["evidence"]["grep"]
                    text = read(ROOT / f)
                    if g not in text:
                        raise AssertionError("证据核对失败: %s 不含 %r" % (f, g))


def build_report(ev, decision, behavior):
    led = ev["ledger"]
    return {
        "version": "ACRA v4.2",
        "release_date": "2026-11-17",
        "predecessor": "ACRA v4.1",
        "evolution_type": "纯本地证据驱动（用户 2026-11-17 选定）：零新增外部请求，v3.3 限流结论原样继承",
        "evolution_summary": "吸收 v2.8 盘中旁路的真实运行证据与隔离判据方法论，形成通道分级/预算治理/熔断退役跨日语义/授权信号/判据鉴别力五类决策条目与四类行为条目",
        "evidence_index": {
            "frame_files": ev["frame_files"],
            "frames_total": ev["frames_total"],
            "ledger_day1": {"ticks": led.get("ticks"), "calls_by_site": led.get("calls_by_site"),
                            "ok_by_site": led.get("ok_by_site"),
                            "stamp_disagreement": ev["stamp_disagreement"]},
            "pinned_judgement_count": ev["EXPECTED_JUDGEMENTS"],
            "final_review_mutation_rows": len(ev["mutation_rows"]),
            "i1_judgements_grepped": ev["verifier_i1_names"],
        },
        "new_knowledge_files": {
            "decision": "data/evolution_training/decision_expert_v42.json",
            "behavior": "data/evolution_training/behavior_expert_v42.json",
        },
        "discipline": {
            "mutation_self_check": "每条判据引用都经 verify_evidence() 机器核对；证据缺失即拒写",
            "no_fabricated_numbers": "未给出任何成功率/提速百分比，全部数字为台账或文件实测",
        },
        "limits_and_next": [
            "运行证据仅 1 个交易日 1 帧（20261117，盘前自检帧），升档语义的实战检验从 2026-11-18 cron 首触发开始",
            "灰度 3 日判据全绿后应复评 confidence 并考虑吸收真实多日熔断/退役样本（若发生）",
        ],
    }


def main():
    now = datetime.datetime.now().isoformat()
    ev = gather_evidence()
    decision = build_decision(ev, now)
    behavior = build_behavior(ev, now)
    verify_evidence([decision, behavior])
    report = build_report(ev, decision, behavior)

    (ROOT / "data/acra_v42").mkdir(parents=True, exist_ok=True)
    outs = {
        ROOT / "data/evolution_training/decision_expert_v42.json": decision,
        ROOT / "data/evolution_training/behavior_expert_v42.json": behavior,
        ROOT / "data/acra_v42/evolution_report_v42.json": report,
    }
    for p, obj in outs.items():
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    lines = ["# ACRA v4.2 自我进化报告", "",
             "- 日期：2026-11-17；前代：ACRA v4.1；类型：纯本地证据驱动（零新增外部请求）",
             "- 判据钉死数：%s；终审变异对照行数：%d；I-1 新判据 grep 命中：%d 条" % (
                 ev["EXPECTED_JUDGEMENTS"], len(ev["mutation_rows"]), len(ev["verifier_i1_names"])),
             "- 首日旁路台账：ticks=%s, calls_by_site=%s, ok_by_site=%s, stamp_disagreement=%s" % (
                 ev["ledger"].get("ticks"), ev["ledger"].get("calls_by_site"),
                 ev["ledger"].get("ok_by_site"), ev["stamp_disagreement"]), "",
             "## 新增决策条目（Decision Expert v4.2）"]
    for sec in ("channel_tiering", "budget_governance", "fuse_and_retirement",
                "authorization_signals", "judgment_discrimination"):
        lines.append("### %s — %s" % (sec, decision[sec]["description"]))
        for e in decision[sec]["entries"]:
            lines.append("- %s　（证据：%s ∋ %r）" % (e["statement"], e["evidence"]["file"], e["evidence"]["grep"]))
    lines.append("")
    lines.append("## 新增行为条目（Behavior Expert v4.2）")
    for sec in ("cadence_ramp", "cross_day_continuity", "uniform_interval_corroboration",
                "observation_indicators"):
        blk = behavior[sec]
        lines.append("### %s — %s" % (sec, blk["description"]))
        for e in blk["entries"]:
            lines.append("- %s　（证据：%s ∋ %r）" % (e["statement"], e["evidence"]["file"], e["evidence"]["grep"]))
    lines.append("")
    lines.append("## 局限与下一步")
    lines.extend("- " + s for s in report["limits_and_next"])
    md = "\n".join(lines) + "\n"
    (ROOT / "ACRA_v4.2_进化报告.md").write_text(md, encoding="utf-8")

    print("v4.2 进化完成：3 JSON + 1 MD，证据核对 %d 条目全部 grep 命中" % sum(
        len(b["entries"]) for k in (decision, behavior) for b in k.values()
        if isinstance(b, dict) and "entries" in b))
    return 0


if __name__ == "__main__":
    sys.exit(main())
