# -*- coding: utf-8 -*-
"""ACRA v4.3 自我进化（纯本地证据驱动，2026-12-20）

输入证据全部来自本地只读文件（v2.8 盘中旁路灰度期帧/台账、设计 spec、验证器、
SDD 台账、v4.2 知识库）；每条知识条目必须携带可机器核对的引用（file + grep 子串），
核对不过直接抛错拒写，不产出无证据的条目。全程不出网：进入即安装 socket 垫片，
任何联网尝试都会抛错。

产出：
  data/evolution_training/decision_expert_v43.json
  data/evolution_training/behavior_expert_v43.json
  data/acra_v43/evolution_report_v43.json
  ACRA_v4.3_进化报告.md
"""
import collections
import datetime
import json
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class _NoNetSocket(socket.socket):
    def __init__(self, *a, **k):
        raise RuntimeError("v4.3 进化脚本禁止联网")


def install_net_shim():
    socket.socket = _NoNetSocket
    socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("v4.3 进化脚本禁止联网"))


install_net_shim()

SPEC = ROOT / "docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md"
COLLECTOR = ROOT / "examples/collector_intraday_v28.py"
VERIFIER = ROOT / "examples/test_intraday_isolation_v28.py"
PROGRESS = ROOT.parent / ".superpowers/sdd/2026-11-16-intraday-sidechannel/progress.md"
FRAME_DIR = ROOT / "data/intraday"
LEDGER = ROOT / "data/intraday_ledger.json"
V42_DECISION = ROOT / "data/evolution_training/decision_expert_v42.json"
V42_BEHAVIOR = ROOT / "data/evolution_training/behavior_expert_v42.json"


def read(p):
    return Path(p).read_text(encoding="utf-8")


def gather_evidence():
    ev = {}
    verifier = read(VERIFIER)
    progress = read(PROGRESS)
    v42d = json.loads(read(V42_DECISION))
    v42b = json.loads(read(V42_BEHAVIOR))

    ev["EXPECTED_JUDGEMENTS"] = verifier.split("EXPECTED_JUDGEMENTS = ")[1].split()[0]

    frames = sorted(FRAME_DIR.glob("*.jsonl"))
    rows = []
    for f in frames:
        rows.extend(json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip())
    ev["frame_files"] = [f.name for f in frames]
    ev["latest_frame"] = frames[-1]
    ev["frames_total"] = len(rows)

    per_day = collections.OrderedDict()
    for f in frames:
        for ln in f.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                per_day.setdefault(f.stem, []).append(json.loads(ln))
    ev["status_counts"] = dict(collections.Counter(r["status"] for r in rows))
    ev["ticks_per_day_dist"] = dict(collections.Counter(len(rs) for rs in per_day.values()))
    trading_statuses = ("ok", "degraded", "session_close_a", "session_close_h")
    ev["ok_days"] = sorted(d for d, rs in per_day.items() if any(x["status"] == "ok" for x in rs))
    ev["close_only_days"] = sorted(
        d for d, rs in per_day.items()
        if rs and all(x["status"] == "session_close_h" for x in rs))
    ev["non_trading_days"] = sorted(
        d for d, rs in per_day.items()
        if all(x["status"] == "non_trading_holiday" for x in rs))
    ev["trading_days_with_frames"] = sorted(
        d for d, rs in per_day.items() if any(x["status"] in trading_statuses for x in rs))

    # 帧里的 calls/ok 是当日累计（roll_ledger 换日归零）：逐帧求和会把累计值重复计入，
    # 必须取每日最后一帧再除以 2（每帧两站各记 1 次）
    day_last_calls = [rs[-1]["calls"] for rs in per_day.values()]
    day_last_ok = [rs[-1]["ok"] for rs in per_day.values()]
    ev["calls_two_sites_total"] = sum(day_last_calls)
    ev["ok_two_sites_total"] = sum(day_last_ok)
    ev["per_site_calls"] = ev["calls_two_sites_total"] // 2
    ev["per_site_ok"] = ev["ok_two_sites_total"] // 2
    ev["ok_rate_per_site"] = (round(ev["per_site_ok"] / ev["per_site_calls"], 4)
                              if ev["per_site_calls"] else None)
    ev["failures_frames"] = sum(1 for r in rows if r.get("failures"))
    ev["stamp_disagreement_max"] = max((r.get("stamp_disagreement", 0) for r in rows), default=0)
    ev["symbols_per_frame"] = sorted({len(r.get("symbols") or {}) for r in rows})
    ev["unfilled_nonempty_frames"] = sum(1 for r in rows if r.get("unfilled_codes"))
    ev["unfilled_fields_nonempty_frames"] = sum(1 for r in rows if r.get("unfilled_fields"))
    ev["cadence_set"] = sorted({r.get("cadence_s") for r in rows})
    ev["forced_frames"] = sum(1 for r in rows if r.get("cadence_forced"))

    first = datetime.datetime.strptime(min(per_day), "%Y%m%d").date()
    last = datetime.datetime.strptime(max(per_day), "%Y%m%d").date()
    missing = []
    d = first
    while d <= last:
        if d.weekday() < 5 and d.strftime("%Y%m%d") not in per_day:
            missing.append(d.strftime("%Y%m%d"))
        d += datetime.timedelta(days=1)
    ev["weekdays_without_frames"] = missing
    ev["ledger"] = json.loads(read(LEDGER))

    ev["v42_decision_confidence"] = v42d.get("confidence", {}).get("value")
    ev["v42_behavior_confidence"] = v42b.get("confidence", {}).get("value")
    ev["progress_has_ruling48"] = "Ruling 48" in progress
    ev["progress_has_tier_full"] = "--tier-full" in progress
    ev["progress_has_revision2"] = "revision 2" in progress
    ev["progress_has_cron_offline"] = "本地 cron 只在 App/运行体在线时执行" in progress
    ev["progress_has_review_job"] = "60ec2b87" in progress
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
    return {
        "version": "4.3",
        "updated_at": now,
        "model": "Decision Expert - 智能决策引擎（v4.3 进化：v2.8 旁路多日灰度实测与升档执行吸收）",
        "predecessor": "4.2",
        "basis": "本文件全部条目为本地证据驱动；未进行任何新的对目标主机实测（零新增外部请求）；v4.2 全部条目原样继承、未重述",
        "inherited_baseline_file": "data/evolution_training/decision_expert_v42.json",
        "ramp_to_full_promotion": {
            "description": "灰度→满速升档：§13 四前置在 10 个有帧交易日/13 帧上全绿，用户批准后只改同一条 cron 的命令行加 --tier-full；full 档参数与 H 窗 16:00 早已写死在代码并被判据钉住（代码零修改）",
            "observed": {
                "trading_days_with_frames": len(ev["trading_days_with_frames"]),
                "ok_days": len(ev["ok_days"]),
                "close_only_days": len(ev["close_only_days"]),
                "non_trading_days": len(ev["non_trading_days"]),
                "frames_total": ev["frames_total"],
                "per_site_calls": ev["per_site_calls"],
                "per_site_ok": ev["per_site_ok"],
                "ok_rate_per_site": ev["ok_rate_per_site"],
                "frames_with_failures": ev["failures_frames"],
                "stamp_disagreement_max": ev["stamp_disagreement_max"],
                "unfilled_codes_nonempty_frames": ev["unfilled_nonempty_frames"],
                "symbols_per_frame": ev["symbols_per_frame"],
                "cadence_set": ev["cadence_set"],
                "weekdays_without_frames": len(ev["weekdays_without_frames"]),
            },
            "entries": [
                entry("升档前置四条（§10 十二条全绿、两站 ok/calls=1.0、零熔断、stamp_disagreement 累计 0）",
                      SPEC, "升档前置"),
                entry("第 2 步定义：降 5 分钟、扩 H 窗到 16:00",
                      SPEC, "**第 2 步**：降 5 分钟、扩 H 窗到 16:00"),
                entry("满速档参数写死在 CAPS['full']（300s/±15s/每站 80/全场 160/80 帧）",
                      COLLECTOR, "'full': {'cadence_s': 300, 'jitter_s': 15, 'per_site': 80, 'total': 160,"),
                entry("H 窗尾 16:00 以常量写死（SESSION_TAIL_H）",
                      COLLECTOR, "SESSION_TAIL_A, SESSION_TAIL_H = '15:00', '16:00'"),
                entry("--tier-full 是进入满速档的唯一开关",
                      COLLECTOR, "tier = 'full' if '--tier-full' in argv else 'ramp'"),
                entry("满速参数已被判据 caps_are_the_spec_numbers 钉死",
                      VERIFIER, "caps_are_the_spec_numbers"),
                entry("升档执行：同一条 cron 只改命令行加 --tier-full（revision 2）",
                      PROGRESS, "--tier-full"),
                entry("升档复评与执行留痕（Ruling 48，2026-12-20）",
                      PROGRESS, "Ruling 48"),
            ],
        },
        "gray_budget_utilization": {
            "description": "灰度期实测预算利用率：每日 1–2 帧，远低于灰度上限 8/站/日；两站全期各 13 次调用全部成功（帧 calls/ok 为当日累计，口径取每日末帧）",
            "observed": {
                "per_site_calls_total": ev["per_site_calls"],
                "per_site_ok_total": ev["per_site_ok"],
                "ok_rate_per_site": ev["ok_rate_per_site"],
                "ticks_per_day_distribution": ev["ticks_per_day_dist"],
                "ledger_last_day": {
                    "date": led.get("date"),
                    "calls_by_site": led.get("calls_by_site"),
                    "ok_by_site": led.get("ok_by_site"),
                    "cadence_s": led.get("cadence_s"),
                    "stop_reason": led.get("stop_reason"),
                },
            },
            "entries": [
                entry("每站当日上限固定表述（灰度 8／满速 80）", SPEC, "per_site_daily_cap"),
                entry("采集器 retries=0，失败只计熔断不重试", COLLECTOR, "retries=0"),
                entry("断帧按槽位计数（missing_frames）", COLLECTOR, "def missing_frames"),
            ],
        },
        "execution_body_dependency": {
            "description": "本地执行体可用性是帧稀疏的主导变量：13 帧零失败而每日仅 1–2 帧、12 个工作日无帧 → 漏帧来自执行体离线/休眠而非通道；0 帧日不计不回补",
            "observed": {
                "frames_with_failures": ev["failures_frames"],
                "weekdays_without_frames": len(ev["weekdays_without_frames"]),
                "fuse_days_by_site": led.get("fuse_days_by_site"),
                "retired_sites": led.get("retired_sites"),
                "consecutive_fuse_by_site": led.get("consecutive_fuse_by_site"),
            },
            "entries": [
                entry("spec §15.5 预先登记同一风险：09:25 cron 依赖机器可执行状态，旁路会同样漏帧",
                      SPEC, "09:25 cron 依赖机器当时在可执行状态"),
                entry("漏帧不回补（历史分钟数据不可得，回补即编造）",
                      SPEC, "不回补"),
                entry("断帧只登记不回补", COLLECTOR, "缺口只登记不回补"),
                entry("进程存活上限 7 小时（process_cap）兜底卡死进程",
                      COLLECTOR, "PROCESS_CAP_S = 7 * 3600"),
                entry("本地 cron 只在 App/运行体在线时执行（整周离线=全槽停摆，Ruling 47）",
                      PROGRESS, "本地 cron 只在 App/运行体在线时执行"),
                entry("一次性复评任务因离线过期未触发，复评于 2026-12-20 补做",
                      PROGRESS, "60ec2b87"),
            ],
        },
        "confidence": {
            "value": 0.92,
            "previous": ev["v42_decision_confidence"],
            "basis": "多日证据面扩到 10 个有帧交易日/13 帧且前置四条全绿、升档已执行，较 v4.2 的 1 帧样本小幅上调；因帧稀疏（每日 1–2 帧）、满速档尚无实战帧、无真实熔断/退役样本，不上调至 0.95+",
        },
    }


def build_behavior(ev, now):
    return {
        "version": "4.3",
        "updated_at": now,
        "model": "Behavior Expert - 行为模式分析引擎（v4.3 进化：多日灰度帧形与满速档节奏参数）",
        "predecessor": "4.2",
        "inherited_baseline_file": "data/evolution_training/behavior_expert_v42.json",
        "cadence_transition": {
            "description": "灰度 60 分钟（jitter 0）在全部 13 帧生效；满速档 5 分钟 ± 15s 抖动（±5%），run_loop 每轮按 cadence±jitter sleep",
            "observed": {
                "gray_cadence_set": ev["cadence_set"],
                "forced_frames": ev["forced_frames"],
                "full_cadence_s": 300,
                "full_jitter_s": 15,
                "jitter_pct_of_cadence": 5.0,
            },
            "entries": [
                entry("节奏下限判据：相邻 tick 间隔 ≥ cadence_s*0.8", SPEC, "cadence_floor_respected"),
                entry("run_loop 每轮 sleep 为 cadence±jitter",
                      COLLECTOR, "caps['cadence_s'] + random.uniform(-caps['jitter_s'], caps['jitter_s'])"),
                entry("cadence_s 随档位写入台账", COLLECTOR, "led['cadence_s'] = caps['cadence_s']"),
                entry("满速档 cadence=300s / jitter=15s 写死",
                      COLLECTOR, "'full': {'cadence_s': 300, 'jitter_s': 15, 'per_site': 80, 'total': 160,"),
                entry("满速档参数被 caps_are_the_spec_numbers 钉死",
                      VERIFIER, "caps_are_the_spec_numbers"),
            ],
        },
        "gray_frame_shape": {
            "description": "灰度实际出帧形：11 个文件 13 帧（1 个非交易日自检帧 + 10 个有帧交易日 12 帧）；多数交易日 1 帧、最高 2 帧；每帧 29 标的、unfilled_codes 全空、stamp_disagreement 全 0",
            "observed": {
                "frame_files": ev["frame_files"],
                "frames_total": ev["frames_total"],
                "status_counts": ev["status_counts"],
                "ticks_per_day_distribution": ev["ticks_per_day_dist"],
                "ok_days": ev["ok_days"],
                "close_only_days": ev["close_only_days"],
                "non_trading_days": ev["non_trading_days"],
                "symbols_per_frame": ev["symbols_per_frame"],
                "unfilled_codes_nonempty_frames": ev["unfilled_nonempty_frames"],
                "unfilled_fields_nonempty_frames": ev["unfilled_fields_nonempty_frames"],
            },
            "entries": [
                entry("实测帧记录 cadence_s=3600（灰度档）", ev["latest_frame"], '"cadence_s": 3600'),
                entry("实测末帧 unfilled_codes 为空", ev["latest_frame"], '"unfilled_codes": []'),
                entry("实测末帧 failures 为空（全期 13 帧同为空，见 observed）",
                      ev["latest_frame"], '"failures": []'),
                entry("status 集合含 non_trading_holiday 与 session_close_h", SPEC, "non_trading_holiday"),
                entry("帧以 append-only 追加落盘", COLLECTOR, "def append_frame"),
            ],
        },
        "execution_body_cadence_dominance": {
            "description": "帧稀疏（每日 1–2 帧、12 个工作日无帧）与零失败并存 → 节奏损失由本地执行体离线/休眠支配，而非通道失败；满速档（80 帧/日）会把这一风险放大得更明显",
            "observed": {
                "frames_total": ev["frames_total"],
                "trading_days_with_frames": len(ev["trading_days_with_frames"]),
                "weekdays_without_frames": len(ev["weekdays_without_frames"]),
                "frames_with_failures": ev["failures_frames"],
                "fuse_days_by_site": ev["ledger"].get("fuse_days_by_site"),
                "retired_sites": ev["ledger"].get("retired_sites"),
            },
            "entries": [
                entry("spec 预先登记：09:25 cron 依赖机器可执行状态，旁路会同样漏帧",
                      SPEC, "09:25 cron 依赖机器当时在可执行状态"),
                entry("本地 cron 只在 App/运行体在线时执行", PROGRESS, "本地 cron 只在 App/运行体在线时执行"),
                entry("漏帧只登记不回补", COLLECTOR, "缺口只登记不回补"),
                entry("复评任务离线过期（Ruling 47/48 留痕）", PROGRESS, "60ec2b87"),
            ],
        },
        "confidence": {
            "value": 0.88,
            "previous": ev["v42_behavior_confidence"],
            "basis": "多日零失败/零报时分歧支持小幅上调；但每日 1–2 帧使 cadence 行为只在 2 帧日各被观察一次，满速 300s 节奏尚无实战样本，v3.3 的 300RPM/间隔结论仍未重测、仅引用",
        },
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
        "version": "ACRA v4.3",
        "release_date": "2026-12-20",
        "predecessor": "ACRA v4.2",
        "evolution_type": "纯本地证据驱动：零新增外部请求；吸收 v2.8 盘中旁路多日灰度实测（11-17~12-17）与升档执行（Ruling 48）证据",
        "evolution_summary": "把灰度期 10 个有帧交易日/13 帧的实测形态、§13 升档前的复核结论与执行记录、以及「本地执行体可用性是帧稀疏主导变量」的教训写入决策/行为知识库，并复评 v4.2 confidence",
        "evidence_index": {
            "frame_files": ev["frame_files"],
            "frames_total": ev["frames_total"],
            "trading_days_with_frames": ev["trading_days_with_frames"],
            "ok_days": ev["ok_days"],
            "close_only_days": ev["close_only_days"],
            "non_trading_days": ev["non_trading_days"],
            "ticks_per_day_distribution": ev["ticks_per_day_dist"],
            "per_site_calls": ev["per_site_calls"],
            "per_site_ok": ev["per_site_ok"],
            "ok_rate_per_site": ev["ok_rate_per_site"],
            "frames_with_failures": ev["failures_frames"],
            "stamp_disagreement_max": ev["stamp_disagreement_max"],
            "symbols_per_frame": ev["symbols_per_frame"],
            "unfilled_codes_nonempty_frames": ev["unfilled_nonempty_frames"],
            "cadence_set": ev["cadence_set"],
            "weekdays_without_frames": ev["weekdays_without_frames"],
            "ledger_last_day": {
                "date": led.get("date"),
                "ticks": led.get("ticks"),
                "calls_by_site": led.get("calls_by_site"),
                "ok_by_site": led.get("ok_by_site"),
                "fuse_days_by_site": led.get("fuse_days_by_site"),
                "retired_sites": led.get("retired_sites"),
                "consecutive_fuse_by_site": led.get("consecutive_fuse_by_site"),
                "stamp_disagreement": led.get("stamp_disagreement"),
                "stop_reason": led.get("stop_reason"),
            },
            "pinned_judgement_count": ev["EXPECTED_JUDGEMENTS"],
            "confidence_v42": {"decision": ev["v42_decision_confidence"],
                               "behavior": ev["v42_behavior_confidence"]},
            "confidence_v43": {"decision": decision["confidence"]["value"],
                               "behavior": behavior["confidence"]["value"]},
        },
        "accounting_correction": "Ruling 48 中「两站 calls=15、ok=15」系把逐帧累计值重复相加；帧 calls/ok 为当日累计（roll_ledger 换日归零），应按每日末帧计：两站各 calls=13、ok=13（11-17 1 帧 + 10 个交易日 12 帧，每帧每站 1 次）。ok/calls=1.0/1.0 不变，§13 前置结论不变；以 Ruling 49 与 v4.3 报告为准",
        "new_knowledge_files": {
            "decision": "data/evolution_training/decision_expert_v43.json",
            "behavior": "data/evolution_training/behavior_expert_v43.json",
        },
        "discipline": {
            "mutation_self_check": "每条条目引用都经 verify_evidence() 机器核对（file ∋ grep）；证据缺失即拒写；另做一次坏 grep 注入的鉴别力对照",
            "no_fabricated_numbers": "全部数字为帧/台账/文件实测或 grep 引用，未给出任何估算或提速百分比",
        },
        "limits_and_next": [
            "满速档（--tier-full，cadence 300s ±15s）尚无任何实战帧；cron 8b534b93 revision 2 下次触发 2026-12-21 09:25 CST 才首次运行",
            "灰度实测帧稀疏（每日 1–2 帧、10 个有帧交易日仅 12 帧、12 个工作日无帧）：根因为本地执行体离线/休眠，非链路缺陷；满速档同样受该风险支配",
            "无真实熔断/退役样本：fuse/retire 语义仍只由离线判据与验证器证明，未被实战触发",
            "confidence 仅小幅上调（decision 0.9→0.92、behavior 0.85→0.88）；待满速档积累多日帧后再评",
        ],
    }


def main():
    now = datetime.datetime.now().isoformat()
    ev = gather_evidence()
    decision = build_decision(ev, now)
    behavior = build_behavior(ev, now)
    verify_evidence([decision, behavior])
    report = build_report(ev, decision, behavior)

    (ROOT / "data/acra_v43").mkdir(parents=True, exist_ok=True)
    outs = {
        ROOT / "data/evolution_training/decision_expert_v43.json": decision,
        ROOT / "data/evolution_training/behavior_expert_v43.json": behavior,
        ROOT / "data/acra_v43/evolution_report_v43.json": report,
    }
    for p, obj in outs.items():
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    n_entries = sum(
        len(b["entries"]) for k in (decision, behavior) for b in k.values()
        if isinstance(b, dict) and "entries" in b)
    lines = ["# ACRA v4.3 自我进化报告", "",
             "- 日期：2026-12-20；前代：ACRA v4.2；类型：纯本地证据驱动（零新增外部请求）",
             "- 证据面：%d 个文件 %d 帧 / %d 个有帧交易日（%d 天 ok 帧 + %d 天收线帧）+ %d 非交易日自检帧；两站各 calls=%d / ok=%d（ok/calls=%s）；零熔断（%d 帧有 failures）；stamp_disagreement 全 0；unfilled_codes 非空帧=%d；每帧 %s 标的；cadence=%s" % (
                 len(ev["frame_files"]), ev["frames_total"],
                 len(ev["trading_days_with_frames"]), len(ev["ok_days"]),
                 len(ev["close_only_days"]), len(ev["non_trading_days"]),
                 ev["per_site_calls"], ev["per_site_ok"], ev["ok_rate_per_site"],
                 ev["failures_frames"], ev["unfilled_nonempty_frames"],
                 ev["symbols_per_frame"], ev["cadence_set"]),
             "- confidence 复评：decision %s→%s；behavior %s→%s" % (
                 ev["v42_decision_confidence"], decision["confidence"]["value"],
                 ev["v42_behavior_confidence"], behavior["confidence"]["value"]),
             "- 口径更正：Ruling 48「calls=15」系逐帧累加重复计入当日累计值；按每日末帧口径两站各 13 次，ok/calls=1.0 不变、§13 前置结论不变",
             "", "## 新增决策条目（Decision Expert v4.3）"]
    for sec in ("ramp_to_full_promotion", "gray_budget_utilization", "execution_body_dependency"):
        blk = decision[sec]
        lines.append("### %s — %s" % (sec, blk["description"]))
        for e in blk["entries"]:
            lines.append("- %s　（证据：%s ∋ %r）" % (e["statement"], e["evidence"]["file"], e["evidence"]["grep"]))
    lines.append("")
    lines.append("## 新增行为条目（Behavior Expert v4.3）")
    for sec in ("cadence_transition", "gray_frame_shape", "execution_body_cadence_dominance"):
        blk = behavior[sec]
        lines.append("### %s — %s" % (sec, blk["description"]))
        for e in blk["entries"]:
            lines.append("- %s　（证据：%s ∋ %r）" % (e["statement"], e["evidence"]["file"], e["evidence"]["grep"]))
    lines.append("")
    lines.append("## 局限与下一步")
    lines.extend("- " + s for s in report["limits_and_next"])
    md = "\n".join(lines) + "\n"
    (ROOT / "ACRA_v4.3_进化报告.md").write_text(md, encoding="utf-8")

    print("v4.3 进化完成：3 JSON + 1 MD，证据核对 %d 条目全部 grep 命中" % n_entries)
    return 0


if __name__ == "__main__":
    sys.exit(main())
