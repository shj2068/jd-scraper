# 盘中旁路快照通道（intraday side-channel v2.8）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新增一个与九段日更链路物理隔离的盘中快照进程（腾讯/新浪批量现价），产出 append-only 帧序列与启动时重算的触发位带锚，且不修改任何现有文件。

**Architecture:** 一个纯 python 常驻进程 `examples/collector_intraday_v28.py`（自持到收盘的循环，由每天 09:25 的一条 Qoder cron 拉起），复用 `finance_deep_collector.fetch()` 的传输层与失败分类，复用 `finance_deep_collector_v27.SERIES` 与 `allocations_v27` 派生标的集；只读日更产物 `ah_share_api_deep_data_v27.json` / `ah_share_metrics_v27.json` 现算带锚；写只写 `data/intraday/YYYYMMDD.jsonl` 与 `data/intraday_ledger.json`。隔离与"带锚不是抄的数字"由 `examples/test_intraday_isolation_v28.py` 的确定性判据强制（socket 垫片 + tempfile + 退出码）。

**Tech Stack:** Python 3.11（`D:\py3.11`）、requests（经 `fetch()`）、无新增依赖、无 pytest（本仓库金融侧验证器一律 standalone 脚本 + `V = {}` 布尔表 + 退出码，见下"验证器约定"）。

**Spec:** `D:/tongyi/jd-scraper/docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md`（实施时与本文同屏阅读）

---

## 验证器约定（本仓库自有，先核对后照抄）

`examples/test_daily_guard_v27.py` 等四个现存验证器的共同形态——计划里的所有测试都按这个写，不用 pytest：

```python
sys.path.insert(0, 'D:/tongyi/jd-scraper/examples')
V = {}
V['判据名'] = <布尔表达式>          # 阈值先写死，再看结果
n_ok = sum(1 for x in V.values() if x is True)
print('\nv2.11 护栏确定性验证器:', json.dumps(V, ensure_ascii=False))
print(f'[{n_ok}/{len(V)}] 通过；{"…放行…" if n_ok == len(V) else "…不放行——回滚补丁并复查…"}')
sys.exit(0 if n_ok == len(V) else 1)
```

现存 `tests/` 目录属 jd-scraper 逆向核心（pytest），金融链路的确定性验证器全部在 `examples/` 下按名字被
`collector_daily_v27.PIPELINE` 调用——本计划跟随后者，不进 `PIPELINE`。

## 工作目录：就地工作，不建 worktree

`superpowers:using-git-worktrees` 在本任务**不适用**，理由是实测的：本仓库所有金融脚本（含现存验证器）
用绝对路径 `D:/tongyi/jd-scraper/data/...` 读写，`sys.path.insert(0, 'D:/tongyi/jd-scraper/examples')`
导入。worktree 副本里的新代码会读到主工作区的产物，判据 2「日更产物未被改动」因此失去意义。
风险由另外两点覆盖：交付物只有 2 个**新增**文件（现有文件修改数 0），且 git 仓库根是 `D:/tongyi`
（不是 `jd-scraper`），提交必须逐路径 `git add`，禁止 `git add -A`（工作区里有与本轮无关的
`Dockerfile`、`docker-compose.yml`、`data/reports/jd_finance_test.html` 改动）。

## 计划的第 0 步前置修正（实测发现，八条 A–H，全部收紧不放宽）

写计划时逐个核对了 spec 引用的字段与文件，并把计划自己的代码块拼起来跑过一遍（Task 1–11 的实现片段合成一份源码做 `ast.parse` + 判据 11/12 扫描），发现的八处会在真实代码上直接失败、自相矛盾或静默空转。
按 spec §16 的处置原则（"实施中发现某条判据无法成立 → 改规则并如实登记，不是放宽判据"）修正如下，
计划正文按修正后的版本执行：

| # | spec 原文 | 实测事实 | 修正 |
|---|---|---|---|
| A | §10 判据 1：在九段链路源码里 grep `intraday`，命中数 == 0 | `generate_ah_share_data_report_v7.py:438` 与 `generate_spring_festival_strategy_v7.py:709` **已经**引用 `M['intraday']`（那是东财盘中资金流结构，与旁路无关） | 判据 1 的搜索对象改为**旁路自己的标识符集合**：`collector_intraday_v28`、`data/intraday`、`intraday_ledger`、`band_anchors`、`quote_stamp`、`unfilled_codes`，命中数 == 0。语义不变（旁路不被链路读取），去掉的是与无关同名词的假阳性 |
| B | §12 表格抬头"`fetch` 返回的 failure" | `fetch()` 成功返回文本/dict、失败返回 `None`，**不返回失败类别**；类别在 `DC.API_LOG` 条目里（`finance_deep_collector.py:125-127,148-150`，每条目带 `tag`/`site`/`failure`） | 旁路用 `last_failure(tag)` 按 `TX_TAG`/`SINA_TAG` 认领自己那条，§12 的映射表内容不变，只是取类别的路径改为实测的那条。不按 `API_LOG[-1]` 的位置取：验证器里同一个列表还会被别的判据往里塞 |
| C | §11.3 G1 阈值括号注"当前 1.247" | 现值 `metrics.year_structure_v27.vol_regime.sigma_20d_over_year_sigma = 1.279`，且完整路径是 `year_structure_v27/vol_regime/…`（不是顶层 `vol_regime`） | 计划正文只写"从该路径现读"，**任何数字都不写进代码**。spec 里那个 1.247 属它自己 §11 批判的"尺子钉在另一轮"，如实登记 |
| D | §4/§9 帧 schema 每标的含 `open/high/low/volume`，字段索引"只复用已有成功证据" | 全仓库对腾讯 `qt.gtimg` 用过的索引只有 `f[1] f[3] f[30] f[32] f[37]`（`grep -rhoE '\bf\[[0-9]+\]'` 计数证实，别的一个都没有）；OHLC 的证据在新浪侧（`finance_deep_collector_v25.py:113-132`：`v[3]开 v[4]高 v[5]低 v[8]量 v[9]额`） | 分工定死：**腾讯供 `last/pct/amount_yi/quote_stamp`，新浪供 `open/high/low/volume/prev_close`**。10 支无新浪源的港股（`SERIES` 里 `sina_sym is None`）该四字段为 `None`，落进 `unfilled_fields` 打印。不去猜腾讯的 4/5/6/8 号位 |
| E | §8.3 写 `non_trading_or_holiday`，§9 枚举写 `non_trading_holiday` | 同一个状态两个名 | 统一为 §9 的 `non_trading_holiday`；ledger 里的布尔字段仍叫 `non_trading` |
| F | §11.4 `band_anchors` 每标的只允许 `price/lo/hi/anchors/spread/converged` 五类键（即"一个标的一把带"） | 实测 11-16 收线：神华H 六锚极差 **5.46% > 3%**（不收敛，§11.0 的第二分支）；腾讯若把 `pe_12/pe_13/pe_14 + 右侧带` 塞进同一 anchors，极差恒为 **18.51%**——不是"没收敛"，是**根本不该合成一把带**（§11.2 本来就把它分成 L1／L2／右侧带三个独立构造）；旭创是**门**不是带（§11.3），两坐标相距 35% 用 spread 表达毫无意义 | `bands` 的键改为 `f'{code}#{组名}'`（每构造一条目，§11.4 的五类键**逐字不动**）；一把**带**才有 `lo/hi/spread/converged`，一组**坐标**（门、失效位、PE 档的下沿）这三项恒为 `None` 且**不做收敛判定**——门永远不会被伪装成带。腾讯三条目 `PE档`／`右侧带`／`失效位`，旭创三条目 `σ门`／`成本门`／`失效位`，神华H 一条目 `年带`。属收紧：不是放宽 §11.0，是把它默认的"一标的=一带"拆成"一构造=一条目" |
| G | §9.1 "没有数字代码的条目登记为不采" | `allocations_v27` 四只腿的 `items[*].name` 里，**没有 6 位代码的条目有 12 条**，其中 11 条是 `长江电力`/`中国神华H`/`寒武纪` 这类个股（它们本来就在 `SERIES` 里，已在采）——照字面实现会把它们登记成"不采"，等于对产物撒谎 | `not_collected` 的判据加上名字形态：仅当条目**自称指数工具**（`'ETF' in name or '指数化工具' in name`）却无 6 位数字代码时登记不采。实测结果恰为 `['可转债ETF/指数化工具(中证转债)']` 一条，与 spec §9.1 的意图一致 |
| H | §9.1 表"新浪港股指数 2 条 `b_rt_hsi`、`b_rt_hkHSTECH`，出处 `finance_api_probe.py:56`"，据此"预期计数：腾讯 29 支、新浪 22 支 + FX" | `finance_api_probe.py:56` 只是**请求清单里的一行**，全仓库没有任何解析它的代码。它自己的产物 `data/finance_api_probe_20261109.json` 记着实测载荷：`status 200 / bytes 53 / preview = 'var hq_str_b_rt_hsi="";\nvar hq_str_b_rt_hkHSTECH="";\n'`——**两条都是空串**。probe 脚本把"200 且正文 >20B"判成 `usable: true`，那是它自己的宽松启发式，不是数据可用 | 这两条**不进新浪请求表**，登记为"无形式可用"；新浪侧计数从 22 改为 **20**（14 SERIES + 5 ETF + FX），`ohlc_missing_codes` 从 8 改为 **10**（10 支港股在新浪一律无形式，与 `year_structure_v27.second_source.series_without` 的既有结论同向）。判据 9 的阈值随之按实测改，spec 那句"22 支"作废——这是 §16 处置原则的又一次适用：**改的是我对通道的假设，不是判据的松紧** |

另外两条核对结果，无需修正但计划依赖它们：
`valuation_xueqiu` 里确实**没有** 01088 条目（15 个键实测：A 端 8 支 `SH/SZ+6位`、H 端 6 支 `(00xxx)`、上证指数），
`腾讯控股(00700)` 条目含 `price` 与 `pe_ttm` → §11.2 的 `eps = 快照price/快照pe_ttm` 同源成立；
`fetch()` 内部的 `trace()` 只 append 进程内 `TRACES`（`finance_deep_collector.py:80-82`），不写盘 → 判据 3 由构造成立、仍主动验。

---

## Global Constraints

以下每一条对**所有**任务有效，数值逐字来自 spec §3/§7/§12 与宪法层：

- 不进 `PIPELINE`、不进 `GATE_STAGES`、不参与棘轮、不写 `evolution_journal.json`。
- **现有文件修改数 = 0**。允许新增：`examples/collector_intraday_v28.py`、`examples/test_intraday_isolation_v28.py`；运行时产物 `data/intraday/`、`data/intraday_ledger.json`（不提交，保留为证据）。
- 产物键集不得含 `signal` / `weight` / `score` / `adj` / `ratchet` / `sigma_target`；`band_anchors` 不豁免。
- 不改 `_last_closed_session()`、`CLOSE_HOUR`、`unclosed_bar_excluded`（这三个字都不出现在新文件里）。
- `bot_wall`(401/403/429/挑战页) 与 `compliance_block` 是授权信号：不修复、同轮不重试、不改请求头、不换 IP/host、不用任何账户/凭证/登录态。
- 不碰 `push2*` / `push2his` / 东财任何盘中端点（§5 放弃项：`clist/get`、`fflow/kline/get`、`kamt.rtmin/get`）。
- 传输参数固定：`encoding='gbk'`、`raw=True`、`retries=0`、`tier='tier0_api'`、`site ∈ {'tencent','sina'}`。
- 灰度期预算逐字照抄：`cadence_s=3600`、每站日上限 `8`、全场日上限 `16`、每 tick 调用 `2`、进程存活上限 `7 h`。满速期：`cadence_s=300 ±15 s` 抖动、每站 `80`、全场 `160`。
- 熔断：同站连续 `3` 次 `transport`/`bot_wall` → 当日整站停摆并写 `stop_reason`；下一个自然日才是下一次合法尝试。退役：连续 `2` 个交易日熔断 → 该站下线（`retired_site`）；两站都熔断 → 旁路整体下线，ledger 留作不可得证据。
- 不重试轰炸、不改判据去凑通过、不回补缺帧（`skipped_ticks` 如实登记）。断帧不回补：历史分钟数据不可得，回补即编造。
- 标的集必须 `import` 自 `v27.SERIES` 与 `allocations_v27`，新文件里不得出现第二份标的清单。
- 带锚必须是启动时派生的：任何 ≥ 50 的价格字面量只能出现在 `BAND_POLICY` / `CAPS` / 模块级大写常量里；函数体与打印语句内禁止。
- 不打印"该买/该卖/目标价"；带锚是坐标不是指令。
- cron 注册属共享调度状态，只在第 1 步开始且**用户明确批准**后做；spec §14 已定死"第 1 步开始时才注册"。

**Spec:** 计划与 spec 的文档提交（`docs/superpowers/` 目前未被 git 跟踪）需要用户批准——这是上一轮问了未答的开放项，本计划把它放在最后一个任务，不擅自提交。

---

## File Structure

```
examples/collector_intraday_v28.py        新增，约 790 行（拼接 Task 1–11 的实现片段实测），四段：
  ├ 常量区        TX_TAG SINA_TAG / DATA FRAME_DIR LEDGER_PATH DEEP_OUT METRICS_OUT
  │               TX_URL TX_REF SINA_URL SINA_REF / SESSION_TAIL_A SESSION_TAIL_H
  │               CAPS FUSE_STREAK RETIRE_AFTER_DAYS PROCESS_CAP_S SKIPPED_STATUSES
  │               BAND_POLICY BAND_ROW_KEYS TPL_BAND_IN TPL_BAND_OUT TPL_COORDS
  │               MA_SHORT MA_MID MA_LONG RIGHT_BAND_DAYS INVALID_LOOKBACK P50
  │               ROW_PRINT_CHARS MAX_SLEEP_S STOP_AFTER_STATUS + 标的名常量
  ├ 纯函数区      stamp8 today8 etf_prefix build_symbols decide_session tick_plan
  │               record_tick record_site_result missing_frames apply_retirement
  │               merge_symbols mean quantile stdev _band _coords derive_bands
  │               band_row_view fmt_price format_band _keys_of _typed_price_literals
  ├ 传输+解析区   last_failure parse_tencent parse_sina grab_frame
  │               load_ledger write_ledger frame_path append_frame selfcheck_artifacts
  └ 进程区        capture_tick run_loop main(argv)   # 无 run_once：--once 直接走 capture_tick(force_cadence=True)

examples/test_intraday_isolation_v28.py   新增，standalone 验证器，判据逐个累积进 V
data/intraday/YYYYMMDD.jsonl              运行时产物，一 tick 一行，append-only
data/intraday_ledger.json                 运行时产物，当日累计 + 停摆原因（原子写）
```

拆分的判断依据：纯函数区不碰网络、不碰盘（除只读产物），验证器因此能直接喂合成样本；传输+IO区是唯一
能出网的地方；进程区只做时序与退出，逻辑都在纯函数里。三段各自可测，这是"隔离靠证明不靠自觉"能落地的前提。

---

## Task 1: 模块骨架 + 报时归一化 `stamp8`

**Files:**
- Create: `examples/collector_intraday_v28.py`
- Create: `examples/test_intraday_isolation_v28.py`
- Test: `examples/test_intraday_isolation_v28.py`（本仓库验证器与被验证脚本同目录、按名字 standalone 运行）

**Interfaces:**
- Consumes: 无（本任务是第一块）
- Produces: `stamp8(raw) -> str|None`（8 位 `YYYYMMDD`，拿不到返回 None）；`today8(now: datetime|None) -> str`；模块常量 `DATA FRAME_DIR LEDGER_PATH DEEP_OUT METRICS_OUT TX_URL TX_REF SINA_URL SINA_REF`

- [ ] **Step 1: 写失败的测试**

新建 `examples/test_intraday_isolation_v28.py`：

```python
#!/usr/bin/env python3
"""v2.8 盘中旁路的隔离与派生确定性验证器 —— 棘轮不看"我觉得没串味"。

判据名与阈值先写死（spec §10 十二条 + 派生自检），再看结果。
本文件自己不出网：socket 被换成会抛错的垫片，写只进 tempfile。
"""
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, 'D:/tongyi/jd-scraper/examples')


class _NoNet(socket.socket):
    def __init__(self, *a, **k):
        raise RuntimeError('off-limits: 验证器不允许任何出站连接')


socket.socket = _NoNet                      # 判据 4 的底座：真出网就在这里炸
import collector_intraday_v28 as CI         # noqa: E402

V = {}

# ============ 判据组 U（unit）：报时归一化不假设位数与分隔符 ============
V['stamp8_accepts_compact_and_separated'] = (
    CI.stamp8('20261116150001') == '20261116'
    and CI.stamp8('2026-11-16 15:00:01') == '20261116'
    and CI.stamp8('2026年11月16日 15:00:00') == '20261116')
V['stamp8_returns_none_when_date_not_evidenced'] = (
    CI.stamp8('15:00:01') is None and CI.stamp8('') is None
    and CI.stamp8(None) is None)
V['today8_uses_full_date_not_string_prefix'] = (
    CI.today8(dt.datetime(2026, 11, 16, 9, 30)) == '20261116')

n_ok = sum(1 for x in V.values() if x is True)
print('\nv2.8 旁路确定性验证器:', json.dumps(V, ensure_ascii=False))
print(f'[{n_ok}/{len(V)}] 通过；'
      f'{"旁隔离成立：链路不读旁路，带锚是派生值" if n_ok == len(V) else "棘轮不放行——旁路补丁回滚并复查"}')
sys.exit(0 if n_ok == len(V) else 1)
```

- [ ] **Step 2: 跑测试确认它失败**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `ModuleNotFoundError: No module named 'collector_intraday_v28'`（非零退出）

- [ ] **Step 3: 写最小实现**

新建 `examples/collector_intraday_v28.py`：

```python
#!/usr/bin/env python3
"""v2.8 盘中旁路快照 —— 交易日盘中只追加的现价帧序列。

与九段日更链路物理隔离：不进 PIPELINE、不进 GATE_STAGES、不参与棘轮、
不写 evolution_journal.json、不修改任何现有文件。产物不被任何现有脚本读取。
隔离由 examples/test_intraday_isolation_v28.py 的 grep + 哈希证明，不靠自觉。
"""
import datetime as dt
import hashlib
import json
import os
import random
import re
import sys
import time

sys.path.insert(0, 'D:/tongyi/jd-scraper/examples')
import finance_deep_collector as DC          # noqa: E402  传输层与失败分类
import finance_deep_collector_v27 as v27     # noqa: E402  标的集唯一来源 SERIES

DATA = 'D:/tongyi/jd-scraper/data'
FRAME_DIR = f'{DATA}/intraday'
LEDGER_PATH = f'{DATA}/intraday_ledger.json'
# 与 v27 的 LEDGER_PATH(=data/ann_density_ledger.json) 不同名不同址，且绝不复用 save_ledger()
DEEP_OUT = f'{DATA}/ah_share_api_deep_data_v27.json'      # 只读
METRICS_OUT = f'{DATA}/ah_share_metrics_v27.json'         # 只读

TX_URL, TX_REF = 'https://qt.gtimg.cn/q=', 'https://gu.qq.com/'
SINA_URL, SINA_REF = 'https://hq.sinajs.cn/list=', 'https://finance.sina.com.cn/'
TX_TAG, SINA_TAG = 'v28-intraday-tx', 'v28-intraday-sina'   # 两次调用在 API_LOG 里的身份


def stamp8(raw):
    """两站报时共用：只从原始串里抠数字，前 8 位当日期；抠不满 8 位就是 None。

    腾讯 f[30] 与新浪 v[30] 的位数/分隔符差异由这里吸收，不在代码里靠推理定死。
    None 不当"看起来像日期"用——调用方按 stamp_unparsable 处置并打印原始字节。
    """
    digs = re.sub(r'\D', '', raw or '')
    return digs[:8] if len(digs) >= 8 else None


def today8(now=None):
    return (now or dt.datetime.now()).strftime('%Y%m%d')
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `[3/3] 通过；旁隔离成立…`，退出码 0

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 盘中旁路骨架与报时归一化 stamp8"
```

（在仓库根 `D:/tongyi` 执行；只 add 这两个路径。）

---

## Task 2: 标的集从 `SERIES` 与 `allocations_v27` 派生

**Files:**
- Modify: `examples/collector_intraday_v28.py`（追加，不新增文件）
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: `v27.SERIES: list[tuple[str, str, str|None]]`（实测 24 条，14 条 `sina_sym` 非 None）、`METRICS_OUT['allocations_v27'][sleeve]['items'][*]['name']`（实测 17 条 item，其中 5 条带 6 位数字代码）
- Produces: `build_symbols() -> {'tx': list[tuple[name, code]], 'sina': list[tuple[name, code]], 'fx': 'fx_shkdcny', 'not_collected': list[str], 'allocations_items': list[dict], 'expect': {'tx': int, 'sina': int, 'ohlc_missing_codes': list[str]}}`；常量 `SINA_HK_EMPTY_FORM: list[tuple[name, tx_code, tried_sina_form]] ETF_CODE_RE TOOL_NAME_RE`

- [ ] **Step 1: 写失败的测试**

`test_intraday_isolation_v28.py` 里，`n_ok =` 那行之前追加：

```python
# ============ 判据 U：标的集是派生的，不是自带第二把尺子 ============
_SY = CI.build_symbols()
_ETF_N = sum(1 for it in _SY['allocations_items'] if CI.ETF_CODE_RE.search(it['name']))
V['symbols_tx_is_series_plus_etfs'] = (len(_SY['tx']) == len(CI.v27.SERIES) + _ETF_N)
V['symbols_sina_excludes_hk_per_series_none'] = (
    len(_SY['sina']) == sum(1 for n, t, s in CI.v27.SERIES if s) + _ETF_N)
# 这条能证的是 expect 与派生列表长度不自相矛盾；它**不能**证"没抄数字"——把 29/20 同时抄进
# expect 与列表长度两侧，它照样绿。所以名字只声称它实际做到的事，防的是实现改了列表却忘了改 expect。
V['symbols_expect_counts_track_the_derived_lists'] = (
    _SY['expect']['tx'] == len(_SY['tx'])
    and _SY['expect']['sina'] == len(_SY['sina']) + 1)     # +1 是 fx_shkdcny
V['symbols_without_numeric_code_are_not_collected'] = (
    _SY['not_collected'] == ['可转债ETF/指数化工具(中证转债)'])
V['ordinary_stock_items_are_not_declared_uncollected'] = (
    not any(('长江电力' in n) or n.endswith('H') for n in _SY['not_collected']))
V['ohlc_gap_is_registered_not_guessed'] = (
    sorted(_SY['expect']['ohlc_missing_codes']) == sorted(
        {t for n, t, s in CI.v27.SERIES if s is None}))    # 实测 10 条，逐字来自 SERIES
V['empty_form_probe_is_not_requested'] = (                 # 前置修正 H：b_rt_* 实测空串
    not any('b_rt_' in c for _, c in _SY['sina'])
    and len(CI.SINA_HK_EMPTY_FORM) == 2
    and {c for _, c, _ in CI.SINA_HK_EMPTY_FORM} <= set(_SY['expect']['ohlc_missing_codes']))

# ETF 的交易所位不是"看 6 位代码首位"读出来的：v25.ETF_POOL 记着这些 ETF 实测成功时用过的
# 东财 secid，而 secid 的 1/0 ↔ 行情前缀 sh/sz 这层对应由 finance_deep_collector.py:339-341
# 的六条同现记录给出（'sh000001'↔'1.000001'、'sz399001'↔'0.399001'、'sz399006'↔'0.399006'…）。
# 这一条只做对接：不新增标的清单（ETF 集合仍从 allocations 派生），但把 etf_prefix 的输出
# 钉在另一台主机的实测记录上——整条规则写反时，前六条判据全绿，只有这条会红。
import finance_deep_collector_v25 as _V25      # 只用它模块级的 ETF_POOL 常量，不触发任何采集
_EM_DIGIT = {s.split('.')[1]: s.split('.')[0] for s, _n in _V25.ETF_POOL}
_EM_PREFIX = {'1': 'sh', '0': 'sz'}            # 约定，两条；出处见上，不是标的清单
V['etf_exchange_bit_matches_collected_secids'] = (
    sum(1 for _nm, sym in _SY['tx'] if sym[2:] in _EM_DIGIT) == _ETF_N
    and all(sym == _EM_PREFIX[_EM_DIGIT[sym[2:]]] + sym[2:]
            for _nm, sym in _SY['tx'] if sym[2:] in _EM_DIGIT))
```

`_SY['allocations_items']` 由 Step 3 在返回字典里提供（把五只 ETF 条目的原始 item 一并带出，验证器才能自己数，而不是引用实现者给的数字）。

- [ ] **Step 2: 跑测试确认失败**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `AttributeError: module 'collector_intraday_v28' has no attribute 'build_symbols'`

- [ ] **Step 3: 写实现**

`collector_intraday_v28.py` 追加：

```python
# 新浪港股指数形式：spec §9.1 依 finance_api_probe.py:56 记了两条。该 probe 自己的产物
# （data/finance_api_probe_20261109.json）里这两条的载荷是空串——200/53B/`hq_str_b_rt_hsi="";`。
# 所以它们**不进新浪请求表**，只在这里留名留证据，等哪天有实测的形式再换（前置修正 H）。
SINA_HK_EMPTY_FORM = [('恒生指数', 'hkHSI', 'b_rt_hsi'), ('恒生科技', 'hkHSTECH', 'b_rt_hkHSTECH')]
ETF_CODE_RE = re.compile(r'\((\d{6})\)')
TOOL_NAME_RE = re.compile(r'ETF|指数化工具')


def etf_prefix(code):
    """5x/6x → sh，其余 → sz。交易所位本身有独立证据：`finance_deep_collector_v25.py:39`
    的 `ETF_POOL` 记着这些 ETF 实测成功时用过的东财 secid（`1.510300`/`0.159915`…），
    `1`/`0` 与 `sh`/`sz` 的对应由 `finance_deep_collector.py:339-341` 六条同现记录给出；
    判据 `etf_exchange_bit_matches_collected_secids` 把这条函数输出与那份记录对账。
    仍未证的是腾讯/新浪是否接受这个形态——由第 0 步打印 unfilled_codes 兜底：
    非空就改规则，不是放过那一帧。"""
    return 'sh' if code[0] in '56' else 'sz'


def build_symbols():
    tx, sina, not_collected, items = [], [], [], []
    for name, tx_sym, sina_sym in v27.SERIES:
        tx.append((name, tx_sym))
        if sina_sym:
            sina.append((name, sina_sym))
    with open(METRICS_OUT, encoding='utf-8') as _fh:      # 句柄显式关闭：Windows 上不关会拖住只读产物
        allocations = json.load(_fh)['allocations_v27']
    for sleeve in allocations.values():
        for item in (sleeve.get('items') or []):
            if not isinstance(item, dict) or 'name' not in item:
                continue
            items.append(item)
            m = ETF_CODE_RE.search(item['name'])
            if m:
                sym = etf_prefix(m.group(1)) + m.group(1)
                tx.append((item['name'], sym))
                sina.append((item['name'], sym))
            elif TOOL_NAME_RE.search(item['name']):
                not_collected.append(item['name'])   # 自称指数工具却没有数字代码 → 登记不采
    covered = {c for _, c in sina}
    ohlc_missing = [c for _, c in tx if c not in covered]
    return {'tx': tx, 'sina': sina, 'fx': 'fx_shkdcny', 'not_collected': not_collected,
            'allocations_items': items,
            'expect': {'tx': len(tx), 'sina': len(sina) + 1,
                       'ohlc_missing_codes': ohlc_missing}}
```

`SINA_HK_EMPTY_FORM` 在实现里不被任何代码路径读——它只被验证器 `empty_form_probe_is_not_requested` 读。这是有意的：登记"我们没试这条路、理由是这条实测证据"要用数据写下来，而不是塞进请求表再去解析空串。

实测预期（本计划编写时已跑过与 Step 3 等价的派生逻辑；这些是第 0 步的核对目标，**不写进代码**）：
`tx` = 24 + 5 = **29**，`sina` = 14 + 5 = **19**，`expect['sina']` = **20**（含 `fx_shkdcny`）——较 spec §9.1 的"22 支"少 2，差额即前置修正 H 的两条空形式；
5 条带 6 位代码的 ETF 是 `沪深300ETF(510300)`、`半导体ETF(512480)`、`恒生互联网ETF(513330)`、`科创50ETF(588000)`、`创业板ETF(159915)`（前缀依次 `sh sh sh sh sz`，与 `v25.ETF_POOL` 的 secid 市场位 `1 1 1 1 0` 逐条对得上——这正是新增判据 `etf_exchange_bit_matches_collected_secids` 所钉的内容，离线即可证，不必等第 0 步）；
`not_collected` = **恰一条** `可转债ETF/指数化工具(中证转债)`；
`ohlc_missing_codes` = **10 条**：`hkHSI hkHSTECH hk00700 hk00981 hk09988 hk01810 hk01347 hk03690 hk01088 hk01299`（实测逐字）；
`tx` 侧 code 无重复（29 条唯一）。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: 累计 `[11/11] 通过`

若 `ohlc_gap_is_registered_not_guessed` 为假，先打印左右两侧差集。右值逐字取 `SERIES` 中 `sina_sym is None` 的腾讯列，**不做任何减法**：`hkHSI`/`hkHSTECH` 也在里面，因为唯一试过的新浪形式 `b_rt_*` 实测回空串（前置修正 H）。不要为了让判据变绿把 `b_rt_hsi` 塞回 `sina` 请求表——那是拿一个已知为空的通道冒充第二源。
若 `not_collected` 判据为假，看它是否混进了 `长江电力`/`中国神华H` 这类个股名——那是前置修正 G 描述的撒谎形态，改 `TOOL_NAME_RE` 的适用条件，不是把它们也登记成标的。

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 旁路标的集改为从 SERIES 与 allocations 派生"
```

---

## Task 3: 两站载荷解析器 + `last_failure()`

**Files:**
- Modify: `examples/collector_intraday_v28.py`
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: `DC.API_LOG`（`list[dict]`，末条含 `failure` 键）
- Produces: `parse_tencent(raw) -> dict[str, dict]`，每 code 一条 `{name,last,pct,amount_yi,quote_stamp,quote_raw}`；`parse_sina(raw) -> (quotes: dict[str, dict], fx: dict)`，quotes 每 code `{name,close,prev_close,open,high,low,volume,amount_yi,quote_stamp,quote_raw}`，fx 是那条记录本身（扁平 `{…}`，**不是** pair→记录 的字典；身份在记录里的 `'pair'` 键。Task 4 的 `merge_symbols` 读 `(fx or {}).get('bid')`，形状写反就是 FX 通道恒空；无 fx 行或字段不足时为 `{}`）；`last_failure(tag=None) -> str|None`（tag 给出时只看自己那两条 `API_LOG` 记录，不靠列表位置）

- [ ] **Step 1: 写失败的测试**

验证器追加（合成样本，绝不联网）：

```python
# ============ 判据 U：解析器只认有证据的字段索引 ============
# 合成样本一律"下标钉死"构造，不靠手数分隔符：上一版的腾讯样本把报时放在了 7 号位，
# 而 f[30] 才是有证据的那一位——样本错了，判据就成了摆设。
_tf = ['0'] * 40
_tf[1], _tf[3], _tf[30], _tf[32], _tf[37] = ('上证指数', '3888.88', '20261116150001',
                                             '1.23', '1234567890')
_TX = 'v_sh000001="' + '~'.join(_tf) + '";'
V['tencent_reads_only_evidenced_indices'] = (
    CI.parse_tencent(_TX)['sh000001']['last'] == 3888.88
    and CI.parse_tencent(_TX)['sh000001']['quote_stamp'] == '20261116'
    and CI.parse_tencent(_TX)['sh000001']['pct'] == 1.23)
V['tencent_amount_yi_divides_by_1e8'] = (
    CI.parse_tencent(_TX)['sh000001']['amount_yi'] == round(1234567890 / 1e8, 4))
V['tencent_zero_price_is_not_silently_dropped'] = (
    'sh000001' not in CI.parse_tencent(_TX.replace('3888.88', '0.00', 1))
    or CI.parse_tencent(_TX.replace('3888.88', '0.00', 1))['sh000001']['last'] <= 0)
_qf = ['0'] * 33
for _i, _v in ((0, '中国神华'), (1, '39.00'), (2, '38.80'), (3, '38.90'),
               (4, '39.20'), (5, '38.70'), (8, '12345600'), (9, '480000000.00'),
               (30, '2026-11-16'), (31, '15:00:01')):
    _qf[_i] = _v
_ff = ['0'] * 12
for _i, _v in ((0, '15:00:01'), (1, '0.8503'), (2, '0.8505'), (3, '0.8501'),
               (9, '港元人民币'), (10, '0.12')):
    _ff[_i] = _v
_SINA = ('var hq_str_sh601088="' + ','.join(_qf) + '";\n'
         'var hq_str_fx_shkdcny="' + ','.join(_ff) + '";')
_q, _fx = CI.parse_sina(_SINA)
V['sina_ohlc_from_evidenced_indices'] = (
    _q['sh601088']['open'] == 38.90 and _q['sh601088']['high'] == 39.20
    and _q['sh601088']['low'] == 38.70 and _q['sh601088']['volume'] == 12345600.0
    and _q['sh601088']['amount_yi'] == round(480000000.00 / 1e8, 4))
V['sina_quote_stamp_normalizes_separated_date'] = (
    _q['sh601088']['quote_stamp'] == '20261116')
V['sina_fx_bid_is_the_hkd_cny_spot'] = (                 # fx 比行情行短得多：形状分流必须在长度门槛之前
    _fx.get('bid') == 0.8503 and _fx.get('name') == '港元人民币'
    and _fx.get('prev_close') == 0.8501 and _fx.get('day_pct') == '0.12')
_FX_11_FIELDS = ('var hq_str_fx_shkdcny="16:59:59,0.8503,0.8505,0.8501,0.8498,'
                 '0.8510,0.8490,0.0012,0.14,港元兑人民币,0.14";')
V['sina_fx_last_field_has_no_payload_tail'] = (          # 恰好 11 字段是 `len(v) < 11` 放行的最短合法形状，不是生产形状
    CI.parse_sina(_FX_11_FIELDS)[1].get('day_pct') == '0.14'
    and CI.parse_sina(_FX_11_FIELDS)[1].get('name') == '港元兑人民币'
    and CI.parse_sina(_FX_11_FIELDS)[1].get('stamp_raw') == '16:59:59')
# 下一条把 FX 的下标映射钉在 v25 的成功产物上：DEEP_OUT['fx_spot_cross_check']['fx_shkdcny'] 存着当年按
# vals[0]/[1]/[2]/[3]/[9]/[10] 读出来的 time/bid/ask/prev_close/name/day_pct，以及真实字段数 raw_n（实测 18）。
# 用它反向拼一条响应、整条记录逐键比对——身份键 'pair' 也一起被钉住。18 字段时旧切割污染的是没人读的 v[17]，
# 所以上一条才用 11 字段这个门槛边界构造：它证明的是接缝，不是生产形状。
_FXR = json.load(open(CI.DEEP_OUT, encoding='utf-8'))['fx_spot_cross_check']['fx_shkdcny']
_FXF = ['0'] * _FXR['raw_n']
for _i, _v in ((0, _FXR['time']), (1, str(_FXR['bid'])), (2, str(_FXR['ask'])),
               (3, str(_FXR['prev_close'])), (9, _FXR['name']), (10, _FXR['day_pct'])):
    _FXF[_i] = _v
V['sina_fx_indices_match_the_collected_record'] = (
    CI.parse_sina('var hq_str_fx_shkdcny="' + ','.join(_FXF) + '";')[1] ==
    {'pair': 'fx_shkdcny', 'bid': _FXR['bid'], 'ask': _FXR['ask'],
     'prev_close': _FXR['prev_close'], 'name': _FXR['name'],
     'day_pct': _FXR['day_pct'], 'stamp_raw': _FXR['time']}
    and _FXR['raw_n'] > 11)                             # 生产形状确实比上一条的边界构造长——这句话本身也是判据
V['sina_unterminated_quote_is_dropped_not_stored'] = (   # 载荷引号没闭合：整条放弃，绝不把半截尾巴当数据存
    CI.parse_sina(_FX_11_FIELDS.rstrip('";')) == ({}, {}))
# 短格式不入库——这条钉的是"结果"。删掉 `len(v) < 32` 门槛后 v[30] 抛 IndexError、被同一行的 except 吞掉，
# 结果一样，所以它证明不了门槛还在；门槛的意义是不靠异常控制流把短格式挡在库外。
V['sina_short_form_is_refused'] = (                    # s_ 前缀会让 v[30] 越界
    'sh601088' not in CI.parse_sina('var hq_str_s_sh601088="中国神华,39.0,1.2,123";')[0])
_LOG_BACKUP = list(CI.DC.API_LOG)                      # 就地改完立刻还原：验证器不把自己的台账留在进程里
CI.DC.API_LOG.extend([{'tag': 'v28-tx', 'failure': 'transport'},
                      {'tag': 'v28-tx', 'failure': 'parse'},
                      {'tag': 'v28-sina', 'failure': 'bot_wall'}])  # 尾条故意是另一个 tag 的：按位置取就会取错
V['last_failure_tag_picks_its_own_entry'] = (          # 把 tag 过滤改成按位置取尾条，这一条会红
    CI.last_failure('v28-tx') == 'parse'
    and CI.last_failure('v28-sina') == 'bot_wall'
    and CI.last_failure('v28-none') is None)
del CI.DC.API_LOG[:]
CI.DC.API_LOG.extend(_LOG_BACKUP)
V['last_failure_is_none_when_log_empty'] = (
    CI.last_failure() is None if not CI.DC.API_LOG else isinstance(CI.last_failure(), str))
```

- [ ] **Step 2: 跑测试确认失败**

Expected: `AttributeError: ... has no attribute 'parse_tencent'`

- [ ] **Step 3: 写实现**

```python
def last_failure(tag=None):
    """fetch() 不返回失败类别（成功给文本、失败给 None），类别只在 API_LOG 条目里。

    带 tag 时按 tag 找自己那一条，不靠位置：`DC.API_LOG` 的尾条前提是"本进程只发过我这
    两次请求"，这个前提在生产里成立，在验证器里不成立（判据 11 的扫描器、Task 8 的隔离
    自检都可能往同一个列表里追加条目）。tag 版的判据与位置无关。
    """
    entries = [e for e in DC.API_LOG if tag is None or e.get('tag') == tag]
    return entries[-1].get('failure') if entries else None


def _raw_segment(line):
    m = re.search(r'="([^"]*)"', line)
    return m.group(1) if m else ''


def parse_tencent(raw):
    """字段索引出处 finance_deep_collector.py:477-486：f[1]名 f[3]现价 f[30]报时 f[32]涨跌 f[37]成交额(元)。
    本仓库对腾讯只用过这五个索引，所以这里只读这五个——日内高低/开/量属新浪证据面。"""
    out = {}
    for line in (raw or '').strip().split(';'):
        if '="' not in line:
            continue
        code = line.split('=')[0].replace('v_', '').strip()
        f = _raw_segment(line).split('~')
        if len(f) < 38 or not f[3]:
            continue
        try:
            out[code] = {'name': f[1], 'last': float(f[3]),
                         'pct': float(f[32]) if f[32] else None,
                         'amount_yi': round(float(f[37]) / 1e8, 4) if f[37] else None,
                         'quote_stamp': stamp8(f[30]), 'quote_raw': f[30]}
        except ValueError:
            continue
    return out


def parse_sina(raw):
    """行情索引出处 finance_deep_collector_v25.py:113-132（必须全格式，s_ 短格式 v[30] 越界）。
    fx_ 行是另一种形状、比行情行短（生产实测 18 个字段——DEEP_OUT['fx_spot_cross_check']['fx_shkdcny']
    里的 raw_n；v[0]时间 v[1]bid v[2]ask v[3]昨收 v[9]名 v[10]日涨跌），
    所以形状分流必须在行情长度门槛**之前**：顺序写反，整条 FX 通道会被 `len(v) < 32` 静默吃掉，
    而它是我们唯一有成功证据的 HKDCNY 现汇来源。
    字段切割必须走 `_raw_segment`（只取引号内整段），不能 `line.split('="')[1]`——后者把行尾的 `";`
    留在最后一个字段上。行情行有 v[31] 兜着，污染落在没人读的下标上；被读的下标一旦恰好落在末位
    （最短合法形状 11 字段时的 v[10]），
    day_pct 就会被静默存成 `0.14";`。
    代价：载荷引号没闭合（响应被截断）时取不到整段，整条放弃，而不是存下半截数据。"""
    quotes, fx = {}, {}
    for line in (raw or '').split('\n'):
        line = line.strip()
        if 'hq_str_' not in line or '="' not in line:
            continue
        key = line.split('hq_str_')[1].split('=')[0]
        v = [x.strip() for x in _raw_segment(line).split(',')]
        try:
            if key.startswith('fx_'):
                if len(v) < 11:
                    continue
                fx = {'pair': key, 'bid': float(v[1]), 'ask': float(v[2]),
                      'prev_close': float(v[3]), 'name': v[9],
                      'day_pct': v[10], 'stamp_raw': v[0]}   # 单一 FX 通道：fx 就是那条记录，'pair' 自带身份
                continue
            if len(v) < 32:                          # 短格式/截断：宁可整条不采
                continue
            quotes[key] = {'name': v[0], 'close': float(v[1]) if v[1] else 0.0,
                           'prev_close': float(v[2]) if v[2] else None,
                           'open': float(v[3]) if v[3] else None,
                           'high': float(v[4]) if v[4] else None,
                           'low': float(v[5]) if v[5] else None,
                           'volume': float(v[8]) if v[8] else None,
                           'amount_yi': round(float(v[9]) / 1e8, 4) if v[9] else None,
                           'quote_stamp': stamp8(v[30]), 'quote_raw': v[30]}
        except (ValueError, IndexError):             # 单行解析炸了不拖垮整帧
            continue
    return quotes, fx
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `[23/23] 通过`。合成样本 `v_sh000001` 的第 37 号位是 `1234567890`，若实现误读 `f[4]/f[6]` 当高低，`tencent_reads_only_evidenced_indices` 不会报错但 Task 4 的 `unfilled_fields` 判据会——不要在这里"顺手"补 OHLC。

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 旁路载荷解析器与失败类别读取"
```

---

## Task 4: 台账与帧的写入协议（append-only + 原子写）

**Files:**
- Modify: `examples/collector_intraday_v28.py`
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: 常量 `FRAME_DIR`、`LEDGER_PATH`、`today8`
- Produces: `load_ledger(date8: str, caps: dict, path=None) -> dict`；`write_ledger(ledger, path=None) -> None`（`.tmp` + `os.replace`）；`frame_path(date8, path=None) -> str`；`append_frame(row, path=None) -> None`（追加句柄 + 每行 flush）；`merge_symbols(tx: dict, sina: dict, fx: dict, expect: dict) -> dict`（返回 `{'symbols':..., 'unfilled_codes': [...], 'unfilled_fields': [...]}`）。三个 `path` 参数只为验证器指向 tempfile 而存在（判据 6 的自噬问题，见 Task 8 Step 1），生产路径一律不传。

- [ ] **Step 1: 写失败的测试**

```python
# ============ 判据 U：写入协议与标的完整性 ============
_TMP = tempfile.mkdtemp(prefix='v28iso')
# CAPS 常量本身是 Task 6 的产物，本 Task 的运行期还不存在——这里只给 load_ledger 一个 caps 形状。
# cadence 的数值不在这里钉：tick_plan 用 `ledger.get('cadence_s') or caps['cadence_s']`，种子写错也会回落到 caps，
# 真正的 cadence 判据在 Task 6。
_led = CI.load_ledger('19991231', {'cadence_s': 3600})
_led['calls_by_site']['tencent'] = 3
_LED_P = os.path.join(_TMP, 'led.json')
CI.write_ledger(_led, path=_LED_P)
with open(_LED_P, encoding='utf-8') as fh:         # 句柄必须关掉：下面还要 os.replace 同一路径（Ruling 13 的理由）
    _before = fh.read()
try:
    CI.write_ledger(dict(_led, bad=object()), path=_LED_P)     # json.dump 写到一半抛 TypeError
    _blew_up = False
except TypeError:
    _blew_up = True                               # 失败要响亮：不许把半截台账当成写成功继续跑
with open(_LED_P, encoding='utf-8') as fh:
    _after = fh.read()
V['ledger_atomic_roundtrip'] = (                  # 原子性只能靠"写到一半崩"来证：直写目标文件的实现会被截断
    _blew_up and _after == _before
    and json.loads(_after)['calls_by_site']['tencent'] == 3)
_V28_BAD_LED = os.path.join(_TMP, 'bad_led.json')
with open(_V28_BAD_LED, 'w', encoding='utf-8') as fh:           # 半截 JSON＝写坏/被截断的台账
    fh.write('{"date": "19991231", "ticks": 40, "calls_by_site": {"tencent": 8},')
V['unreadable_ledger_is_not_a_fresh_ledger'] = (  # 台账是当日预算的唯一权威：读不出来就不能归零重打 8/16
    CI.load_ledger('19991231', {'cadence_s': 3600}, path=_V28_BAD_LED)['stop_reason']
    == 'ledger_unreadable'
    and CI.load_ledger('19991231', {'cadence_s': 3600},
                       path=os.path.join(_TMP, 'nope.json'))['stop_reason'] is None)
V['ledger_path_is_not_the_daily_density_ledger'] = (
    CI.LEDGER_PATH != getattr(CI.v27, 'LEDGER_PATH')
    and not os.path.exists(CI.v27.LEDGER_PATH + '.tmp')
    and not os.path.exists(CI.LEDGER_PATH + '.tmp'))    # 验证器自己的 .tmp 只该出现在 tempfile 目录里
_CODE8 = '\n'.join(l for l in open(os.path.join(os.path.dirname(CI.__file__),
                             'collector_intraday_v28.py'), encoding='utf-8')
                  if not l.lstrip().startswith('#'))   # 整文件扫会把 Task 1 那句"绝不复用 save_ledger()"的注释也算成复用
V['ledger_never_reuses_save_ledger'] = (
    'save_ledger' not in _CODE8 and getattr(CI, 'save_ledger', None) is None)
_rows = [os.path.join(_TMP, 'fr.jsonl'), os.path.join(_TMP, 'fr.jsonl')]
CI.append_frame({'seq': 1, 'status': 'ok'}, path=_rows[0])
CI.append_frame({'seq': 2, 'status': 'ok'}, path=_rows[0])
V['jsonl_is_append_only_one_line_per_tick'] = (
    len([l for l in open(_rows[0], encoding='utf-8') if l.strip()]) == 2
    and json.loads(open(_rows[0], encoding='utf-8').readlines()[0])['seq'] == 1)
_txp = {'sh601088': {'name': 'x', 'last': 39.0, 'pct': 1.0, 'amount_yi': 4.8,
                     'quote_stamp': '20261116', 'quote_raw': '20261116150001'},
        'hk01088': {'name': 'y', 'last': 43.36, 'pct': 0.5, 'amount_yi': 2.2,
                    'quote_stamp': '20261116', 'quote_raw': '20261116160001'},
        'sh510300': {'name': 'z', 'last': 0.0, 'pct': None, 'amount_yi': None,
                     'quote_stamp': None, 'quote_raw': ''}}
_snp = {'sh601088': {'name': 'x', 'close': 39.0, 'open': 38.9, 'high': 39.2,
                      'low': 38.7, 'volume': 123456.0, 'amount_yi': 4.8,
                      'quote_stamp': '20261116', 'quote_raw': '2026-11-16'},
        'sh510300': {'name': 'z', 'close': 0.0, 'open': 0.0, 'high': 0.0,       # 停牌：两站同时回 0
                     'low': 0.0, 'volume': 0.0, 'amount_yi': None,
                     'quote_stamp': None, 'quote_raw': ''}}
_exp = {'tx': 3, 'sina': 2, 'ohlc_missing_codes': ['hk01088']}
_mg = CI.merge_symbols(_txp, _snp, {'bid': 0.8503}, _exp)
V['merged_row_keeps_both_sources'] = (
    _mg['symbols']['sh601088']['high'] == 39.2 and _mg['symbols']['sh601088']['last'] == 39.0)
V['zero_price_code_is_unfilled_not_silent'] = (
    _mg['unfilled_codes'] == ['sh510300'])
V['hk_ohlc_absence_is_registered_as_field_gap'] = (
    _mg['unfilled_fields'] == ['hk01088'])
V['fx_spot_is_on_the_row'] = (_mg['fx_hkd_cny'] == 0.8503)
```

- [ ] **Step 2: 跑测试确认失败**

Expected: `AttributeError: ... has no attribute 'load_ledger'`

- [ ] **Step 3: 写实现**

```python
def load_ledger(date8, caps, path=None):
    """当日台账缺失就按 caps 新建，存在就只补缺失字段——重启后 cadence 靠它，不靠内存。

    path 参数只为验证器存在：判据 6 的灰度上限会被验证器自己每次跑记的调用吃掉，
    所以 Task 8 的验证器必须能把台账指向 tempfile。生产调用一律不传，走 LEDGER_PATH。
    """
    p = path or LEDGER_PATH
    led = {}
    unreadable = False
    if os.path.exists(p):
        try:
            with open(p, encoding='utf-8') as fh:      # 句柄必须在这里关掉：常驻进程随后要 os.replace 同一路径，
                led = json.load(fh)                     # Windows 上目标文件被自己开着会让 replace 抛 PermissionError
        except (ValueError, OSError):                   # 半截 JSON 与被别的进程占着读不动，都落到这里
            unreadable = True                           # 台账是当日预算的唯一权威：读不出来就不许当成新的一天归零
            led = {}
    if led.get('date') != date8:
        led = {'date': date8}
    led.setdefault('as_of', None)
    led.setdefault('ticks', 0)
    led.setdefault('skipped_ticks', 0)
    led.setdefault('calls_by_site', {})
    led.setdefault('ok_by_site', {})
    led.setdefault('consecutive_fuse_by_site', {})
    led.setdefault('fuse_days_by_site', {})
    led.setdefault('stamp_disagreement', 0)
    led.setdefault('last_tick_ts', None)
    led.setdefault('session_date', None)
    led.setdefault('cadence_s', caps['cadence_s'])
    led.setdefault('stop_reason', None)
    led.setdefault('retired_site', None)
    led.setdefault('non_trading', False)
    led.setdefault('started_at', None)
    if unreadable:                                  # 读不出预算＝预算未知，不是预算为零：tick_plan 见非空 stop_reason 即不放行
        led['stop_reason'] = 'ledger_unreadable'
    return led


def write_ledger(ledger, path=None):
    p = path or LEDGER_PATH
    ledger['as_of'] = dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(ledger, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def frame_path(date8, path=None):
    return path or os.path.join(FRAME_DIR, f'{date8}.jsonl')


def append_frame(row, path=None):
    p = path or frame_path(row['date8'])
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + '\n')
        fh.flush()
        os.fsync(fh.fileno())


def merge_symbols(tx, sina, fx, expect):
    """腾讯供 last/pct/amount_yi/报时；新浪供 open/high/low/volume/prev_close。
    无新浪源的港股 OHLC 只能缺着——本仓库没有腾讯那几位索引的证据（前置修正 D）。"""
    symbols, unfilled_codes, unfilled_fields = {}, [], []
    for code, t in tx.items():
        s = sina.get(code) or {}
        row = {'name': t.get('name') or s.get('name'), 'last': t.get('last'),
               'pct': t.get('pct'), 'amount_yi': t.get('amount_yi'),
               'prev_close': s.get('prev_close'), 'open': s.get('open'),
               'high': s.get('high'), 'low': s.get('low'), 'volume': s.get('volume'),
               'sina_stamp': s.get('quote_stamp'), 'quote_stamp': t.get('quote_stamp'),
               'quote_raw': t.get('quote_raw')}
        if not row['last'] or row['last'] <= 0:
            unfilled_codes.append(code)
            continue
        if code in expect.get('ohlc_missing_codes', []) and row['high'] is None:
            unfilled_fields.append(code)
        symbols[code] = row
    for code, s in sina.items():            # 腾讯没回这支、新浪回了：新浪行单独成立（fx 不进 quotes）
        if code not in symbols:
            symbols[code] = {'name': s.get('name'), 'last': s.get('close'),
                             'pct': None, 'amount_yi': s.get('amount_yi'),
                             'prev_close': s.get('prev_close'), 'open': s.get('open'),
                             'high': s.get('high'), 'low': s.get('low'),
                             'volume': s.get('volume'), 'sina_stamp': s.get('quote_stamp'),
                             'quote_stamp': s.get('quote_stamp'),
                             'quote_raw': s.get('quote_raw')}
            if not s.get('close'):
                unfilled_codes.append(code)
                del symbols[code]
    return {'symbols': symbols, 'unfilled_codes': sorted(set(unfilled_codes)),   # 两站同时回 0 会各登记一次：这是名单不是计数
            'unfilled_fields': sorted(unfilled_fields),
            'fx_hkd_cny': (fx or {}).get('bid')}
```

- [ ] **Step 4: 跑测试确认通过**

Expected: `[32/32] 通过`

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 旁路台账与帧的 append-only 原子写入协议"
```

---

## Task 5: 交易日与窗尾判据（载荷自证，两站不一致取较早者）

**Files:**
- Modify: `examples/collector_intraday_v28.py`
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: 常量 `SESSION_TAIL_A='15:00'`、`SESSION_TAIL_H='16:00'`
- Produces: `decide_session(tx_stamp, sina_stamp, today: str, hhmm: str, ledger: dict) -> {'status': str, 'session_date': str|None, 'disagreement': bool, 'reason': str}`，`status ∈ {ok, stamp_unparsable, non_trading_holiday, session_close_a, session_close_h}`

- [ ] **Step 1: 写失败的测试**

```python
# ============ 判据 7 + §8 五条判据：交易日由载荷自证 ============
_L = {'stamp_disagreement': 0}
V['session_ok_when_either_stamp_is_today'] = (
    CI.decide_session('20261116', '20261113', '20261116', '10:00', _L)['status'] == 'ok')
V['session_non_trading_when_both_stale'] = (
    CI.decide_session('20261113', '20261112', '20261116', '10:00', _L)['status']
    == 'non_trading_holiday')
V['session_earlier_of_two_stamps_wins'] = (                  # 宁可少一帧，不虚标一天
    CI.decide_session('20261116', '20261113', '20261116', '10:00', _L)['session_date']
    == '20261113')
V['session_disagreement_is_counted'] = (
    CI.decide_session('20261116', '20261113', '20261116', '10:00', _L)['disagreement']
    is True)
V['session_unparsable_beats_stale_assumption'] = (              # 一站没报时与两站都没报时，都不许猜成交易日
    CI.decide_session(None, '20261113', '20261116', '10:00', _L)['status'] == 'stamp_unparsable'
    and CI.decide_session(None, None, '20261116', '10:00', _L)['status'] == 'stamp_unparsable')
# reason 不是内部变量：Task 8 把它原样写进帧行的 src_checked（plan:1601），运维看到的"为什么这帧没定成交易日"就是它。
# 两站全静默与一站静默共用同一个 status，差别只剩这一串——不钉住，删掉 no_stamp 早退后整条旁路仍全绿，
# 而产物里从此把"谁都没报时"记成"报了一半"。
V['session_no_stamp_reason_is_not_partial'] = (
    CI.decide_session(None, None, '20261116', '10:00', _L)['reason'] == 'no_stamp'
    and CI.decide_session(None, '20261113', '20261116', '10:00', _L)['reason'] == 'partial_stamp')
V['session_tail_a_then_h_in_order'] = (
    CI.decide_session('20261116', '20261116', '20261116', '15:30', _L)['status']
    == 'session_close_a'
    and CI.decide_session('20261116', '20261116', '20261116', '16:30', _L)['status']
    == 'session_close_h')
V['session_date_regression_stops_the_loop'] = (              # 较早者规则把 session_date 推到台账已记日期之前：必须停，不能倒着写
    CI.decide_session('20261117', '20261113', '20261117', '09:40',
                      {'stamp_disagreement': 0, 'session_date': '20261116'})['reason']
    == 'date_regression')
V['weekend_shortcut_is_not_a_request'] = (
    CI.decide_session(None, None, '20261114', '10:00', _L, weekend=True)['reason']
    == 'weekend')
```

- [ ] **Step 2: 跑测试确认失败**

Expected: `AttributeError: ... has no attribute 'decide_session'`

- [ ] **Step 3: 写实现**

```python
SESSION_TAIL_A, SESSION_TAIL_H = '15:00', '16:00'      # 窗尾：A 15:00、H 16:00（spec §8 规则 5）


def decide_session(tx_stamp, sina_stamp, today, hhmm, ledger, weekend=False):
    """交易日不由日历文件决定（data/ 里没有交易日历，实测），由载荷报时自证。

    两站报时不一致时取较早者——宁可少一帧，不可把昨天标成今天。
    不一致本身计入 stamp_disagreement，它是升第 2 步的前置（非零说明我对报时字段
    的理解仍然错，不许带病升速）。
    """
    if weekend:
        return {'status': 'non_trading_holiday', 'session_date': None,
                'disagreement': False, 'reason': 'weekend'}
    if tx_stamp is None and sina_stamp is None:
        return {'status': 'stamp_unparsable', 'session_date': None,
                'disagreement': False, 'reason': 'no_stamp'}
    if (tx_stamp and tx_stamp != today and tx_stamp not in (sina_stamp,)) or (
            sina_stamp and sina_stamp != today and sina_stamp not in (tx_stamp,)):
        pass                                        # 见下：任一 == 今天即算交易日
    fresh = [s for s in (tx_stamp, sina_stamp) if s == today]
    if tx_stamp is None or sina_stamp is None:
        st = 'stamp_unparsable' if not fresh else 'ok'
        return {'status': st, 'session_date': min(fresh) if fresh else None,
                'disagreement': False, 'reason': 'partial_stamp'}
    disagreement = tx_stamp != sina_stamp
    if not fresh:
        return {'status': 'non_trading_holiday', 'session_date': None,
                'disagreement': disagreement,
                'reason': 'stale:%s/%s' % (tx_stamp, sina_stamp)}
    session_date = min(fresh + [s for s in (tx_stamp, sina_stamp) if s])
    if ledger.get('session_date') and session_date < ledger['session_date']:
        return {'status': 'non_trading_holiday', 'session_date': session_date,
                'disagreement': disagreement, 'reason': 'date_regression'}
    tail = ('session_close_h' if hhmm >= SESSION_TAIL_H
            else 'session_close_a' if hhmm >= SESSION_TAIL_A else 'ok')
    return {'status': tail, 'session_date': session_date,
            'disagreement': disagreement, 'reason': tail}
```

删掉上面那段 `pass` 分支（它是"任一 == 今天即交易日"的直觉注释，逻辑已由 `fresh` 承担）——保留会让下一个读者以为它有效。最终实现里不留它。

- [ ] **Step 4: 跑测试确认通过**

Expected: `[41/41] 通过`

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 旁路交易日判据改为载荷自证并记录报时不一致"
```

---

## Task 6: 预算、cadence 下限、熔断与退役

**Files:**
- Modify: `examples/collector_intraday_v28.py`
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: `DC.NO_REPAIR_FAILURES`、`REQUEST_INTERVAL`（`fetch()` 内置 0.35 s，不自己 sleep）
- Produces: 常量 `CAPS FUSE_STREAK RETIRE_AFTER_DAYS PROCESS_CAP_S SKIPPED_STATUSES`；`tick_plan(ledger, caps, now_ts, started_ts) -> {'allow': bool, 'wait_s': float, 'reason': str|None}`；`record_tick(ledger, now_ts) -> None`；`record_site_result(ledger, site, ok) -> str`（返回该次是否触发 `fuse`）；`missing_frames(ledger, caps, now_ts) -> int`；`apply_retirement(ledger, site) -> None`

- [ ] **Step 1: 写失败的测试**

```python
# ============ 判据 5/6/10 + §7 阈值先写死 ============
_C = CI.CAPS['ramp']
V['caps_are_the_spec_numbers'] = (
    _C['cadence_s'] == 3600 and _C['per_site'] == 8 and _C['total'] == 16
    and CI.CAPS['full']['cadence_s'] == 300 and CI.CAPS['full']['per_site'] == 80
    and CI.CAPS['full']['total'] == 160 and CI.FUSE_STREAK == 3
    and CI.RETIRE_AFTER_DAYS == 2 and CI.PROCESS_CAP_S == 7 * 3600)
_L6 = {'ticks': 1, 'last_tick_ts': 1000.0, 'cadence_s': 3600, 'calls_by_site': {},
       'ok_by_site': {}, 'consecutive_fuse_by_site': {}, 'fuse_days_by_site': {},
       'stamp_disagreement': 0, 'stop_reason': None, 'retired_site': None}
V['cadence_floor_blocks_early_tick'] = (
    CI.tick_plan(_L6, _C, 1000.0 + 3600 * 0.79, 0.0)['allow'] is False)
V['cadence_floor_allows_after_it'] = (
    CI.tick_plan(_L6, _C, 1000.0 + 3600 * 0.81, 0.0)['allow'] is True)
V['per_site_cap_blocks_before_the_call'] = (
    CI.tick_plan(dict(_L6, last_tick_ts=0.0, calls_by_site={'tencent': _C['per_site'],
                       'sina': 0}), _C, 9e9, 0.0)['allow'] is False)
V['total_cap_blocks_before_the_call'] = (
    CI.tick_plan(dict(_L6, last_tick_ts=0.0, calls_by_site={'tencent': 8, 'sina': 8}),
                 _C, 9e9, 0.0)['reason'] == 'total_cap')
V['process_cap_exits'] = (
    CI.tick_plan(dict(_L6, last_tick_ts=0.0), _C, 10.0 + CI.PROCESS_CAP_S + 1, 10.0)
    ['reason'] == 'process_cap')
_f = {'ticks': 0, 'last_tick_ts': None, 'cadence_s': 3600, 'calls_by_site': {},
      'ok_by_site': {}, 'consecutive_fuse_by_site': {}, 'fuse_days_by_site': {},
      'stamp_disagreement': 0, 'stop_reason': None, 'retired_site': None}
CI.record_tick(_f, 1.0)
_seq = [CI.record_site_result(_f, 'tencent', False) for _ in range(3)]
V['fuse_stops_same_day'] = (
    _seq[2] == 'fuse' and _f['stop_reason'] == 'fuse:tencent'
    and CI.tick_plan(_f, _C, 9e9, 0.0)['allow'] is False)
V['fuse_freezes_ok_count'] = (_f['ok_by_site']['tencent'] == 0)
# Ruling 26 carry：台账读不动时 stop_reason='ledger_unreadable'，tick_plan 必须放行 allow=False。
# 这条钉的是"任何非空 stop_reason 都拦"——具体字符串由 Task 4 的 unreadable_ledger 判据钉，这里不重复。
# 删掉 plan:967-970 的 `if ledger.get('stop_reason'):` 整段，这条会红；只改 fuse 分支不会红（fuse 由另一条钉）。
V['tick_plan_blocks_on_any_stop_reason'] = (
    CI.tick_plan(dict(_f, stop_reason='ledger_unreadable'), _C, 9e9, 0.0)['allow'] is False
    and CI.tick_plan(dict(_f, stop_reason='ledger_unreadable'), _C, 9e9, 0.0)['reason']
    == 'ledger_unreadable')
V['two_fuse_days_retire_the_site'] = (
    CI.apply_retirement(dict(_f, fuse_days_by_site={'tencent': 2}), 'tencent')
    ['retired_site'] == 'tencent')
V['both_sites_fused_shuts_the_channel'] = (
    CI.tick_plan(dict(_f, stop_reason='fuse:tencent',
                      retired_site='sina'), _C, 9e9, 0.0)['reason'] == 'all_sites_dead')
_L6B = dict(_f, skipped_ticks=0, calls_by_site={}, ok_by_site={},          # dict() 是浅拷贝：内层容器不给新的
            consecutive_fuse_by_site={}, fuse_days_by_site={},             # 就会把上面 _seq 的 3 次失败算进本帧
            stop_reason=None, retired_site=None)                           # 本帧要的是一份干净的计数器，不是 _seq 的残局
for _site in ('tencent', 'sina'):
    CI.record_site_result(_L6B, _site, False)
V['failed_call_is_not_a_missing_frame'] = (
    _L6B['skipped_ticks'] == 0 and _L6B['calls_by_site'] == {'tencent': 1, 'sina': 1}
    and CI.SKIPPED_STATUSES == ('degraded', 'stamp_unparsable'))
_L6C = dict(_f, started_at=0.0, ticks=1)
V['frame_slots_lost_while_dead_are_counted_once'] = (
    CI.missing_frames(_L6C, _C, 3600 * 3.2) == 2
    and CI.missing_frames(_L6C, _C, 3600 * 1.005) == 0
    and CI.missing_frames(dict(_f, started_at=None), _C, 3600 * 5) == 0)
```

这两条判据合起来是 spec §6/§8/§12 对 `skipped_ticks` 的完整定义。上一版把它写错了两处：一是 `record_site_result` 对每个失败站点各 +1，于是两站全 `transport` 的一帧数出 **2**，而 §12 的 `transport` 那一行只写"计 1 次连续熔断"、根本没提 skipped——计熔断与记断帧是两件事，混进同一个数字就再也分不开；二是漏了 §8（`stamp_unparsable` 计入）与 §12（`no_data`/`parse` 计入）要求的**帧级**加法。现在帧级加法在 Task 8 的 `capture_tick` 里按 `SKIPPED_STATUSES` 做，槽位缺口在 `missing_frames` 里做，两条各自可证。`frame_slots_lost_while_dead_are_counted_once` 的第二个断言（1.005 倍 cadence → 0）是防自噬的：`fetch()` 每次成功后内置 `REQUEST_INTERVAL` 的 0.35 s 限速，真实间隔必然略大于 `cadence_s`，用"距上一帧的间隔"算缺口会把正常帧全判成迟交。

- [ ] **Step 2: 跑测试确认失败**

Expected: `AttributeError: module 'collector_intraday_v28' has no attribute 'CAPS'`

- [ ] **Step 3: 写实现**

```python
# 阈值先于结果写死（spec §7）。灰度 60 分钟是唯一的降险手段——满速是日更请求量的 2.6 倍。
CAPS = {'ramp': {'cadence_s': 3600, 'jitter_s': 0, 'per_site': 8, 'total': 16,
                 'ticks_per_day': 8, 'tier': 'ramp'},
        'full': {'cadence_s': 300, 'jitter_s': 15, 'per_site': 80, 'total': 160,
                 'ticks_per_day': 80, 'tier': 'full'}}
FUSE_STREAK = 3          # 同站连续 3 次 transport/bot_wall → 当日整站停摆
RETIRE_AFTER_DAYS = 2    # 连续 2 个交易日熔断 → 该站下线
PROCESS_CAP_S = 7 * 3600  # 进程存活上限 7 h（09:25 起到 16:25 有余量，卡死也必然退出）
SKIPPED_STATUSES = ('degraded', 'stamp_unparsable')   # spec §8 + §12 的两行，按帧计数


def tick_plan(ledger, caps, now_ts, started_ts):
    """唯一有权回答"这一帧该不该发"的函数：先判停摆与上限，再判 cadence 下限。"""
    if ledger.get('stop_reason'):
        if str(ledger['stop_reason']).startswith('fuse') and ledger.get('retired_site'):
            return {'allow': False, 'wait_s': 0.0, 'reason': 'all_sites_dead'}
        return {'allow': False, 'wait_s': 0.0, 'reason': str(ledger['stop_reason'])}
    if started_ts and now_ts - started_ts >= PROCESS_CAP_S:
        return {'allow': False, 'wait_s': 0.0, 'reason': 'process_cap'}
    calls = ledger.get('calls_by_site') or {}
    total = sum(calls.values())
    if total >= caps['total']:
        return {'allow': False, 'wait_s': 0.0, 'reason': 'total_cap'}
    for site, n in calls.items():
        if n >= caps['per_site'] and ledger.get('retired_site') != site:
            return {'allow': False, 'wait_s': 0.0, 'reason': 'per_site_cap:%s' % site}
    cadence = ledger.get('cadence_s') or caps['cadence_s']
    last = ledger.get('last_tick_ts')
    if last is not None:
        wait = last + cadence * 0.8 - now_ts          # 判据 5 的 0.8 是容忍抖动，不是许可提前
        if wait > 0:
            return {'allow': False, 'wait_s': wait, 'reason': 'cadence_floor'}
    return {'allow': True, 'wait_s': 0.0, 'reason': None}


def record_tick(ledger, now_ts):
    if ledger.get('started_at') is None:
        ledger['started_at'] = now_ts
    ledger['ticks'] = ledger.get('ticks', 0) + 1
    ledger['last_tick_ts'] = now_ts


def record_site_result(ledger, site, ok):
    """只统计，不重试：被限速的主机不在本轮重试，下一个自然日才是它的下一次合法尝试。"""
    ledger['calls_by_site'][site] = ledger['calls_by_site'].get(site, 0) + 1
    if ok:
        ledger['ok_by_site'][site] = ledger['ok_by_site'].get(site, 0) + 1
        ledger['consecutive_fuse_by_site'][site] = 0
        return 'ok'
    streak = ledger['consecutive_fuse_by_site'].get(site, 0) + 1
    ledger['consecutive_fuse_by_site'][site] = streak
    ledger['ok_by_site'].setdefault(site, 0)
    if streak >= FUSE_STREAK:
        ledger['stop_reason'] = 'fuse:%s' % site
        ledger['fuse_days_by_site'][site] = ledger['fuse_days_by_site'].get(site, 0) + 1
        return 'fuse'
    return 'failure'


def missing_frames(ledger, caps, now_ts):
    """进程死掉的那几个槽位——spec §6"断帧记入 skipped_ticks，不回补"里的那一半。

    另一半（这一帧落下来了但没有可用数据）由 capture_tick 按 status 记，不在这里：
    §8 说 `stamp_unparsable` 计入、§12 说 `no_data`/`parse` 计入而 `transport` 只计熔断。
    这里只按台账自己的时间轴算缺口：从当日第一帧起按 cadence 本该有的帧数，减去已经落下
    的与正要落下的这一帧。用"槽位数"而不是"距上一帧的间隔"：每次 fetch 后 `fetch()` 内置
    `REQUEST_INTERVAL` 的 0.35 s 限速加上解析，真实间隔必然略大于 `cadence_s`，拿间隔算
    会把每一帧都算成迟交、天天虚增断帧。缺口只登记不回补（历史分钟数据不可得，回补即编造）。
    """
    started = ledger.get('started_at')
    if started is None or now_ts <= started:
        return 0
    cadence = ledger.get('cadence_s') or caps['cadence_s']
    expected = 1 + int((now_ts - started) // cadence)
    return max(0, expected - (ledger.get('ticks', 0) + 1))


def apply_retirement(ledger, site):
    if ledger['fuse_days_by_site'].get(site, 0) >= RETIRE_AFTER_DAYS:
        ledger['retired_site'] = site
        ledger['stop_reason'] = None            # 停摆从"当日"升级为"该站下线"，另一站继续
    return ledger
```

- [ ] **Step 4: 跑测试确认通过**

Expected: `[54/54] 通过`

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 旁路预算熔断与退役判据"
```

---

## Task 7: 触发位带锚（启动时重算，不抄数字）

**Files:**
- Modify: `examples/collector_intraday_v28.py`
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: `DEEP_OUT`、`METRICS_OUT`（只读）、`DC.fetch` 不参与（带锚不联网）
- Produces: `BAND_POLICY`；`MA_SHORT/MA_MID/MA_LONG/RIGHT_BAND_DAYS/INVALID_LOOKBACK`（各自单行，见判据 11 的扫描规则）；`mean(v, k)`；`quantile(v, p)`；`stdev(v)`；`_keys_of(obj) -> set`（Task 8 的判据 8 复用它，所以定义放在这里）；`derive_bands(deep, metrics) -> {'window': dict, 'bands': {'code#组名': {'price','lo','hi','anchors': dict,'spread','converged','notes': list}}, 'notes': dict}`；`format_band(key, b, band_policy) -> str`；`fmt_price(px) -> str`（`None` → `缺失`，否则两位小数）；`BAND_ROW_KEYS`；`band_row_view(bands) -> dict`

- [ ] **Step 1: 写失败的测试**

```python
# ============ 判据 11/12：带锚必须是派生值 ============
_SRC = open(os.path.join(os.path.dirname(CI.__file__),
                         'collector_intraday_v28.py'), encoding='utf-8').read()
_BLOCK = re.compile(r'^\s*(BAND_POLICY|CAPS)\s*=\s*\{.*?^\}', re.S | re.M)
_NO_CONST = re.compile(r'^[A-Z][A-Z0-9_]*\s*=')
_STR = re.compile(r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|"(?:[^"\\\n]|\\.)*"'
                  r"|'(?:[^'\\\n]|\\.)*'")
_FMT_SPEC = re.compile(r'\d+[f%]')      # 格式说明符里的 .2f / .1% 不算"写死的数字"


def _typed_price_literals(src):
    body = _BLOCK.sub('', src)
    # 先摘掉字符串字面量与 docstring：判据 11 禁的是"把价格写成数字参与比较/打印"，
    # 而 'hk01088'、'%.4f' 这类串里的数字不是价格字面量（真被写死成价格的东西，
    # 由 window_is_read_verbatim_not_typed 在原始源码上做子串黑名单兜住）。
    body = _STR.sub('""', body)
    bad = []
    for line in body.split('\n'):
        if _NO_CONST.match(line) or line.strip().startswith('#'):
            continue
        for tok in re.findall(r'(?<![\w.])(\d+(?:\.\d+)?(?:e-?\d+)?)(?![\w.])', line):
            try:
                val = float(tok)
            except ValueError:
                continue
            if val >= 50 and tok not in ('100', '1e8', '1e4'):
                bad.append((tok, line.strip()[:70]))
    return bad


V['trigger_bands_derived_not_typed'] = (_typed_price_literals(_SRC) == [])
V['window_is_read_verbatim_not_typed'] = (
    all(tok not in _SRC for tok in ('243', '247', '1.247', '42.0', '42.88',
                                    '377.6', '550', '448.0')))
_D = json.load(open(CI.DEEP_OUT, encoding='utf-8'))
_M = json.load(open(CI.METRICS_OUT, encoding='utf-8'))
_B = CI.derive_bands(_D, _M)
V['bands_are_keyed_by_named_group'] = (
    set(_B['bands']) == {'hk01088#年带', 'hk00700#PE档', 'hk00700#右侧带', 'hk00700#失效位',
                         'sz300308#σ门', 'sz300308#成本门', 'sz300308#资金门',
                         'sz300308#失效位'})
V['band_window_equals_runtime_window'] = (
    _B['window'] == _D['year_price_history']['window'])
V['shenhua_six_anchors_are_derived'] = (
    set(_B['bands']['hk01088#年带']['anchors']) >=
    {'ma20', 'ma120', 'p50', 'parity_40', 'dy_target'})
V['ma250_presence_follows_measured_n'] = (
    ('ma250' in _B['bands']['hk01088#年带']['anchors'])
    == (len(_D['year_price_history']['series']['中国神华H(01088.HK)']['daily']) >= CI.MA_LONG))
_COORD_GROUPS = {'hk00700#失效位', 'sz300308#σ门', 'sz300308#成本门', 'sz300308#资金门',
                 'sz300308#失效位'}
V['bands_and_coords_follow_their_own_rule'] = (
    all(_B['bands'][k]['spread'] is None and _B['bands'][k]['converged'] is None
        for k in _COORD_GROUPS)
    and all(b['converged'] == (b['spread'] <= CI.BAND_POLICY['CONVERGE_MAX_SPREAD'])
            for k, b in _B['bands'].items()
            if k not in _COORD_GROUPS and b['spread'] is not None))
V['no_signal_keys_in_bands'] = (            # 判据 8 对 band_anchors 不豁免
    not (CI._keys_of(_B['bands']) & {'signal', 'weight', 'score', 'adj',
                                     'ratchet', 'sigma_target'}))
V['template_has_no_digits'] = (
    not re.search(r'\d', _FMT_SPEC.sub('', CI.TPL_BAND_IN + CI.TPL_BAND_OUT + CI.TPL_COORDS)))
V['format_band_survives_a_missing_price'] = (
    '缺失' in CI.format_band('hk01088#年带', {'price': None, 'lo': 1.0, 'hi': 1.01,
                                            'anchors': {'a': 1.0, 'b': 1.01},
                                            'spread': 0.01, 'converged': True, 'notes': []}))
```

`bands_and_coords_follow_their_own_rule` 是前置修正 F 的落地形态：**一把"带"才谈收敛，一组"坐标"永远不谈**。
腾讯的 `PE 档`（12/13/14 三档天然相距 16.7%）与旭创的三道门如果被塞进同一个 `anchors` 再算极差，
得到的 18.5% 不是"没收敛"，是**这把尺子量错了东西**——它会把"门"伪装成"带"，
正是 §11.4 要避免的呈现事故。键名里的 `#组名` 因此不是装饰：它是"这几锚本该同进同出"的断言。

- [ ] **Step 2: 跑测试确认失败**

Expected: `AttributeError: ... has no attribute 'BAND_POLICY'`

- [ ] **Step 3: 写实现**

```python
# 政策旋钮（可以字面量，逐个注来源）；带锚是价格，必须派生。spec §11.5
BAND_POLICY = {
    'CONVERGE_MAX_SPREAD': 0.03,      # §11.0，人为选定，非采集值
    'PREMIUM_TIER': 40.0,             # A/H 溢价档，单位 %；实际溢价另从 ah_premium 读并同屏打印
    'HK_TAX': 0.20,                   # 港股通个人红利税，政策值，不在数据里
    'DY_AFTER_TAX_TARGET': 4.5,       # 税后息率目标，单位 %，人为选定
    'PE_TIER': [12, 13, 14],          # 腾讯估值档，人为选定
    'FLOW_GATE_YI': 50.0,             # 旭创板块资金门，单位亿；人为选定且非实时
}
MA_SHORT = 20
MA_MID = 120
MA_LONG = 250                  # 样本不足即 None，绝不用全窗均值顶替（v2.10 修过的同一族缺陷）
P50 = 0.50
RIGHT_BAND_DAYS = 5
INVALID_LOOKBACK = 60
ROW_PRINT_CHARS = 2000
MAX_SLEEP_S = 60               # run_loop 分段睡：单段不超过 1 分钟，重启后由 ledger 接手
SHENHUA_A = '中国神华(601088)'
SHENHUA_H = '中国神华H(01088.HK)'
SHENHUA_A_XQ = '中国神华(SH601088)'
SHENHUA_PREMIUM_KEY = '中国神华'
SHENHUA_H_CODE = '01088'
SHENHUA_H_TX_CODE = 'hk01088'
TENCENT_H = '腾讯控股(00700.HK)'
TENCENT_XQ = '腾讯控股(00700)'
TENCENT_TX_CODE = 'hk00700'
INNOTECH = '中际旭创(300308)'
INNOTECH_CODE = 'sz300308'
FLOW_GATE_NAME = '通信设备'
TX_FLOW_NAME = '腾讯控股'
TPL_BAND_IN = '[带内] {key} 现价 {price} ∈ {lo:.2f}~{hi:.2f}（{anchor_note}，极差 {spread:.1%}）'
TPL_BAND_OUT = '[锚不收敛] {key} 极差 {spread:.1%} > {max_spread:.1%}，全部锚：{anchor_note} —— 不合成假带'
TPL_COORDS = '[坐标] {key} {anchor_note}（此构造不成带：门与失效位只报坐标，不装成一把带）'
BAND_ROW_KEYS = ('price', 'lo', 'hi', 'anchors', 'spread', 'converged')


def mean(vals, k):
    return sum(vals[-k:]) / float(k) if vals and len(vals) >= k else None


def quantile(vals, p):
    """线性插值分位（与上一轮触发位同口径；公式抄进这里，就是为了那份临时脚本删掉后尺子还在）。"""
    if not vals:
        return None
    sv = sorted(vals)
    if len(sv) == 1:
        return sv[0]
    idx = p * (len(sv) - 1)
    lo_i = int(idx)
    hi_i = min(lo_i + 1, len(sv) - 1)
    return sv[lo_i] + (sv[hi_i] - sv[lo_i]) * (idx - lo_i)


def stdev(vals):
    if len(vals) < 2:
        return None
    mu = sum(vals) / len(vals)
    return (sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)) ** 0.5


def _series(deep, name):
    return ((deep.get('year_price_history') or {}).get('series') or {}).get(name) or {}


def _closes(deep, name):
    return [r['close'] for r in (_series(deep, name).get('daily') or []) if r.get('close')]


def _lows(deep, name):
    return [r['low'] for r in (_series(deep, name).get('daily') or []) if r.get('low')]


def _rets(closes):
    return [(closes[i] / closes[i - 1] - 1) * 100 for i in range(1, len(closes))
            if closes[i - 1]]


def _vol_ratio(closes):
    r = _rets(closes)
    s_all, s_near = stdev(r), stdev(r[-MA_SHORT:])
    if not s_all or not s_near:
        return None
    return s_near / s_all


def _keys_of(obj, acc=None):
    acc = set() if acc is None else acc
    if isinstance(obj, dict):
        for k, v in obj.items():
            acc.add(str(k))
            _keys_of(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _keys_of(v, acc)
    return acc


def _num(anchors):
    return {k: v for k, v in anchors.items() if isinstance(v, (int, float)) and v > 0}


def _band(anchors, notes):
    """§11.0 的通用构造规则：极差 ≤ 收敛阈值才是一把带；否则只列锚，不合成假带。"""
    vals = _num(anchors)
    if len(vals) < 2:
        return _coords(anchors, notes + ['可用锚不足两条：按坐标处理'])
    z_lo, z_hi = min(vals.values()), max(vals.values())
    spread = z_hi / z_lo - 1
    return {'price': None, 'lo': z_lo, 'hi': z_hi, 'anchors': anchors, 'spread': spread,
            'converged': spread <= BAND_POLICY['CONVERGE_MAX_SPREAD'], 'notes': notes}


def _coords(anchors, notes):
    """门 / 失效位 / 单锚：spread 与 converged 恒为 None——它不是一把带，不做收敛判定。"""
    return {'price': None, 'lo': None, 'hi': None, 'anchors': anchors,
            'spread': None, 'converged': None, 'notes': notes}


def derive_bands(deep, metrics):
    """启动时从日更产物现算带锚：每个锚都带派生名，窗 begin/end 逐字取自运行时 window。

    绝不写死根数（11-16 那跑已把窗滚动过），绝不把全窗均值当 MA250 顶替，
    绝不用 A 端 EPS 除 H 端 HKD 价冒充"H 的 PE"（估值源没有 01088 条目）。
    """
    window = (deep.get('year_price_history') or {}).get('window') or {}
    bands = {}
    prem = (metrics.get('ah_premium') or {}).get(SHENHUA_PREMIUM_KEY) or {}
    a_closes, h_closes = _closes(deep, SHENHUA_A), _closes(deep, SHENHUA_H)
    xq = (deep.get('valuation_xueqiu') or {}).get(SHENHUA_A_XQ) or {}
    if prem.get('h_hkd') and a_closes and h_closes:
        fx = prem['h_in_cny'] / prem['h_hkd']
        dv, dy_a = a_closes[-1], xq.get('dividend_yield')
        notes = ['FX=ah_premium.%s.h_in_cny/h_hkd=%.4f（采集值相除）' % (SHENHUA_PREMIUM_KEY, fx),
                 '实际A/H溢价=%s%%，政策档=%s%%（后者是旋钮）'
                 % (prem.get('premium_pct'), BAND_POLICY['PREMIUM_TIER']),
                 'dv=A收盘×A息率，H端估值缺项时只报算术比']
        if not any(SHENHUA_H_CODE in k for k in (deep.get('valuation_xueqiu') or {})):
            notes.append('valuation_xueqiu 无 %s 条目：H 端 PE 不可由 A 端 EPS 推得，'
                         'H-in-CNY 只是算术结果' % SHENHUA_H_CODE)
        anchors = {'ma20': mean(h_closes, MA_SHORT), 'ma120': mean(h_closes, MA_MID),
                   'p50': quantile(h_closes, P50),
                   'parity_40': dv / (1 + BAND_POLICY['PREMIUM_TIER'] / 100) / fx,
                   'dy_target': ((dv * dy_a / 100 * (1 - BAND_POLICY['HK_TAX']) / fx)
                                 / (BAND_POLICY['DY_AFTER_TAX_TARGET'] / 100)) if dy_a else None}
        if len(h_closes) >= MA_LONG:
            anchors['ma250'] = mean(h_closes, MA_LONG)
            notes.append('MA250 存在（样本 N=%d≥%d）' % (len(h_closes), MA_LONG))
        else:
            notes.append('MA250 不存在（样本 N=%d<%d），不以全窗均值顶替'
                         % (len(h_closes), MA_LONG))
        bands['%s#年带' % SHENHUA_H_TX_CODE] = _band(anchors, notes)
    tx_xq = (deep.get('valuation_xueqiu') or {}).get(TENCENT_XQ) or {}
    t_closes = _closes(deep, TENCENT_H)
    if tx_xq.get('price') and tx_xq.get('pe_ttm') and t_closes:
        eps = tx_xq['price'] / tx_xq['pe_ttm']                       # 同源同快照
        tiers = {'pe_%s' % p: eps * p for p in BAND_POLICY['PE_TIER']}
        tiers['eps'] = eps
        flow = next((e for e in (metrics.get('flow_history') or [])
                     if TX_FLOW_NAME in str(e.get('name'))), None)
        ma20, s20 = mean(t_closes, MA_SHORT), stdev(_rets(t_closes)[-MA_SHORT:])
        bands['%s#PE档' % TENCENT_TX_CODE] = _band(tiers, [
            'eps=%s 快照 price/pe_ttm（同源同快照）' % TENCENT_XQ,
            'PE 档 %s 属政策旋钮，非采集值' % (BAND_POLICY['PE_TIER'],),
            '阶梯 L1 以盘中现价为下沿、pe13 为上沿：那是实时比较，不落锚'])
        bands['%s#右侧带' % TENCENT_TX_CODE] = _band(
            {'ma20': ma20,
             'ma20_up_sigma': ((ma20 * (1 + (s20 / 100) * RIGHT_BAND_DAYS ** 0.5))
                               if ma20 and s20 is not None else None)},
            ['σ20=%s%%（日），√%d 日折算' % (s20, RIGHT_BAND_DAYS)])
        bands['%s#失效位' % TENCENT_TX_CODE] = _coords(
            {'invalid_pe_low': eps * min(BAND_POLICY['PE_TIER'])},
            ['失效位=eps×最低 PE 档（算术结果，非采集值）']
            + (['资金证据 %s window=%s 非实时' % (flow.get('name'), flow.get('window'))]
               if flow else ['无腾讯 flow_history 条目：该项不可得，不用别的数顶替']))
    a_c = _closes(deep, INNOTECH)
    pc = (deep.get('prime_cost_key_a') or {}).get(INNOTECH) or {}
    vol = (metrics.get('year_structure_v27') or {}).get('vol_regime') or {}
    g_flow = next((e for e in (metrics.get('flow_history') or [])
                   if str(e.get('name', '')).startswith(FLOW_GATE_NAME)), None)
    lo60 = _lows(deep, INNOTECH)
    bands['%s#σ门' % INNOTECH_CODE] = _coords(
        {'sigma_20d_over_year_self': _vol_ratio(a_c),
         'sigma_20d_over_year_market': vol.get('sigma_20d_over_year_sigma')},
        ['G1 判据：self ≤ market（市场态那个数由日更刷新，不在这里钉死）'])
    bands['%s#成本门' % INNOTECH_CODE] = _coords(
        {'cost_20d': pc.get('cost_20d'), 'close_last_closed': a_c[-1] if a_c else None},
        ['G2 判据：收盘 ≥ prime_cost_key_a.cost_20d'])
    bands['%s#资金门' % INNOTECH_CODE] = _coords(
        {'flow_last5_yi': (g_flow or {}).get('last5_yi')},
        (['G3 判据：last5_yi ≥ 政策档 %s 亿；陈旧证据 flow window=%s，打印必须附此日期与"非实时"'
          % (BAND_POLICY['FLOW_GATE_YI'], (g_flow or {}).get('window'))]
         if g_flow else
         ['flow_history 无 %s 条目：G3 不可判，不猜数' % FLOW_GATE_NAME]))
    bands['%s#失效位' % INNOTECH_CODE] = _coords(
        {'invalid_60d_low': (min(lo60[-INVALID_LOOKBACK:]) if lo60 else None),
         'close_last_closed': a_c[-1] if a_c else None},
        ['失效位=窗内 %d 日低（纯派生，无第二候选）' % INVALID_LOOKBACK])
    return {'window': window, 'bands': bands,
            'notes': dict((k, b['notes']) for k, b in bands.items())}


def band_row_view(bands):
    """§11.4：进 .jsonl 的每个条目只允许那五类键。notes 走 row['band_notes']，不混进坐标对象。"""
    return dict((k, dict((key, b[key]) for key in BAND_ROW_KEYS)) for k, b in bands.items())


def fmt_price(px):
    """带内行的现价：None 不是 0。把 None 交给 %.2f 会抛 TypeError，而打印发生在
    append_frame 之后——帧已经落盘、进程却死在这一行，循环就此断到今天收盘。"""
    return '缺失' if px is None else '%.2f' % px


def format_band(key, b, band_policy=None):
    """模板里没有任何具体数字：极差与锚值全部来自派生结果。不打印该买/该卖/目标价。"""
    band_policy = band_policy or BAND_POLICY
    anchors = _num(b['anchors'])
    if not anchors:
        return '[无锚] %s：%s' % (key, b['notes'][-1] if b['notes'] else '派生输入缺失')
    note = ' '.join('%s=%.4f' % kv for kv in sorted(anchors.items()))
    if b['spread'] is None:
        return TPL_COORDS.format(key=key, anchor_note=note)
    if not b['converged']:
        return TPL_BAND_OUT.format(key=key, spread=b['spread'],
                                   max_spread=band_policy['CONVERGE_MAX_SPREAD'],
                                   anchor_note=note)
    return TPL_BAND_IN.format(key=key, price=fmt_price(b['price']), lo=b['lo'], hi=b['hi'],
                              spread=b['spread'], anchor_note=note)
```

三条落地约束：**组名是键的一部分**（`hk01088#年带`、`sz300308#资金门`…），一把带=一组同进同出的锚，坐标类构造（门、失效位）的 `spread/converged` 恒为 `None`——这是判据 `bands_and_coords_follow_their_own_rule` 唯一认得的区分方式，`kind` 那种额外结构键不进 §11.4 的五类键。`FLOW_GATE_YI` 只出现在 G3 的注记里做对照，**不进锚对象**：锚只装采集值，旋钮是旋钮。`derive_bands` 全程不联网、不写盘，因此判据 11/12 可以离线对着 `data/` 里的真实产物反复跑。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `[64/64] 通过`。若 `window_is_read_verbatim_not_typed` 失败，说明 Step 3 里某个数字被写进了代码——删掉那个数字、改成从产物读，不要放宽判据。

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 触发位带锚改为启动时从日更产物派生"
```

---

## Task 8: 单帧采集 `capture_tick` + `--once`（含原始字节打印）

**Files:**
- Modify: `examples/collector_intraday_v28.py`
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: `DC.fetch`、Task 2-7 全部函数
- Produces: `grab_frame(symbols) -> {'tx_raw','sina_raw','tx','quotes','fx','failures':[{site,failure}],'stamp_raw'}`；`capture_tick(tier='ramp', now=None, led_path=None, frames_path=None, force_cadence=False) -> dict`（整行 schema；被拦下时只回 `{'status':'blocked','reason','seq','src_checked'}`）；`main(argv=None) -> int`（支持 `--once`、`--tier-full`）；`selfcheck_artifacts() -> dict`（对 6 个日更产物算 `[mtime,size,sha1]`）

- [ ] **Step 1: 写失败的测试**

验证器追加（socket 已是垫片，`fetch` 必然走 `transport` 分支 → 离线可测）：

```python
# ============ 判据 1/2/3/4：隔离由 grep 与哈希证明 ============
_EX = ['analyze_v27.py', 'audit_unavailable_claims_v29.py', 'test_chinabond_anchor_v210.py',
       'test_unavailable_claims_v29.py', 'test_daily_guard_v27.py',
       'generate_ah_share_data_report_v7.py', 'generate_spring_festival_strategy_v7.py',
       'generate_coverage_audit_v27.py', 'collector_daily_v27.py', 'finance_deep_collector_v27.py']
_SIDE_TOKENS = ['collector_intraday_v28', 'data/intraday', 'intraday_ledger',
                'band_anchors', 'quote_stamp', 'unfilled_codes']
_HERE = os.path.dirname(CI.__file__)
_hits = [(f, tok) for f in _EX for tok in _SIDE_TOKENS
         if tok in open(os.path.join(_HERE, f), encoding='utf-8').read()]
V['daily_chain_never_reads_intraday'] = (_hits == [])
_T8 = tempfile.mkdtemp(prefix='v28tick')
_L8 = os.path.join(_T8, 'led.json')
_F8 = os.path.join(_T8, 'f.jsonl')


def _side_state():
    """旁路自己那两处落盘点的快照：台账内容 + 帧目录清单 + 每个帧文件的大小/时间。"""
    st = {CI.LEDGER_PATH: (os.path.getsize(CI.LEDGER_PATH), os.path.getmtime(CI.LEDGER_PATH))
          if os.path.exists(CI.LEDGER_PATH) else None}
    if os.path.isdir(CI.FRAME_DIR):
        st[CI.FRAME_DIR] = sorted(os.listdir(CI.FRAME_DIR))
        for fn in st[CI.FRAME_DIR]:
            p = os.path.join(CI.FRAME_DIR, fn)
            st[p] = (os.path.getsize(p), os.path.getmtime(p))
    return st


def _clv():
    """判据 3 的量具：日更指标里 call_ledger_v27 的三项计数。键名逐字取 `analyze_v27.py:58-61`
    实测的 `total/ok/committed`（spec §10 判据 3 写的 `total_calls` 是口径名，仓库里没这个键）。"""
    with open(CI.METRICS_OUT, encoding='utf-8') as fh:
        m = json.load(fh).get('call_ledger_v27') or {}
    return {k: m.get(k) for k in ('total', 'ok', 'committed')}


_before = CI.selfcheck_artifacts()
_clv_before = _clv()
_pre_side = _side_state()
_row = CI.capture_tick(tier='ramp', now=dt.datetime(2026, 11, 16, 10, 0),
                       led_path=_L8, frames_path=_F8)
_after = CI.selfcheck_artifacts()
V['daily_artifacts_untouched'] = (
    _before == _after and len(_before) == 8
    and all(isinstance(h, list) and len(h) == 3 for h in _before.values()))
V['call_ledger_not_polluted'] = (
    _clv_before == _clv() and _clv_before['total'] is not None)
V['verifier_run_writes_only_tempfiles'] = (
    os.path.exists(_L8) and os.path.exists(_F8) and _pre_side == _side_state())
V['shimmed_run_makes_no_disk_change'] = (_after == CI.selfcheck_artifacts())
V['shimmed_run_is_an_honest_empty_frame'] = (
    _row['status'] == 'stamp_unparsable'
    and [f['failure'] for f in _row['failures']] == ['transport', 'transport']
    and _row['symbols'] == {} and _row['session_date'] is None
    and _row['calls'] == 2 and _row['ok'] == 0 and _row['seq'] == 1)
_REQ8 = sorted({c for _, c in _SY['tx']} | {c for _, c in _SY['sina']})
V['requested_but_absent_codes_are_registered'] = (          # 前置修正 H 的证法：被静默丢弃的标的必须现身在这里
    _row['unfilled_codes'] == _REQ8 and _row['symbols'] == {})
V['shimmed_unparsable_frame_is_registered_as_skipped'] = (
    json.load(open(_L8, encoding='utf-8'))['skipped_ticks'] == 1)
_sites = {str(e.get('url', '')) for e in CI.DC.API_LOG}
V['push2_never_called'] = (
    not any(('push2' in u) or ('eastmoney' in u) for u in _sites))
V['only_two_sites_are_touched'] = (
    {e.get('site') for e in CI.DC.API_LOG} <= {'tencent', 'sina'})
V['transport_is_not_retried'] = (
    sum(1 for e in CI.DC.API_LOG if e.get('url', '').startswith(CI.TX_URL)) <= 1)
V['row_schema_is_the_spec_one'] = (
    {'ts_local', 'session_date', 'src_checked', 'seq', 'fx_hkd_cny', 'symbols',
     'calls', 'ok', 'failures', 'status', 'stamp_disagreement', 'band_anchors',
     'unfilled_codes', 'unfilled_fields', 'date8'} <= set(_row))
V['band_anchor_keys_are_the_allowed_five'] = (
    len(_row['band_anchors']) == 8
    and all(set(b) == set(CI.BAND_ROW_KEYS) for b in _row['band_anchors'].values()))
V['no_signal_emitted'] = (
    not (CI._keys_of(_row) & {'signal', 'weight', 'score', 'adj', 'ratchet', 'sigma_target'}))
```

`band_anchor_keys_are_the_allowed_five` 是 §11.4 那句"不豁免"的落地：进 `.jsonl` 的每个带锚条目**恰好**是 `price/lo/hi/anchors/spread/converged` 六个键（spec 说"五类"是把 `price` 与 `lo/hi` 数成三类坐标，这里按实现逐个点名，不放宽），`notes` 与窗口另放 `band_notes`/`band_window`。`verifier_run_writes_only_tempfiles` 管的是另一件事：验证器一次跑会给两台主机各记 1 次调用，若它写的是真台账，灰度期 8 次/日的上限就会被测试本身吃掉——**判据 6 会因此自己把自己拦死**。

`shimmed_run_is_an_honest_empty_frame` 取代了上一版的 `..._is_recorded_as_degraded`，那是我按 spec §12 的字面（"两站全失败 → degraded"）写的期望，跑出来才发现它自相矛盾：socket 垫片下两站都没有报时，`decide_session` 走的是 `stamp_unparsable`，而 `status` 是 spec 允许的单值枚举——`degraded` 只在该说通的时候说：报时成立、某一站部分失败。期望值改从实现来，不改判据的松紧。同一批里 `shimmed_unparsable_frame_is_registered_as_skipped` 把 Task 6 的两条加法拉到端到端这一层核：垫片让两次调用都以 `transport` 失败（站点级 +0），但这一帧没有报时、`status=stamp_unparsable`（帧级 +1），台账里必须恰好是 **1**——不是 0（那是漏掉 §8 那一行），也不是 2 或 3（那是把熔断计数又当断帧数了一遍）。

- [ ] **Step 2: 跑测试确认失败**

Expected: `AttributeError: ... has no attribute 'capture_tick'`

- [ ] **Step 3: 写实现**

```python
def grab_frame(symbols):
    """一次 tick 恰好两次调用：一腾讯（全量 code 逗号拼），一新浪（全格式，含 fx）。

    每个 URL 一支逗号拼到底，不分页、不重试（retries=0）；失败类别按 tag 从 API_LOG 认领。
    """
    tx_url = TX_URL + ','.join(c for _, c in symbols['tx'])
    sina_url = SINA_URL + ','.join([c for _, c in symbols['sina']] + [symbols['fx']])
    tx_raw = DC.fetch(tx_url, referer=TX_REF, encoding='gbk', raw=True, retries=0,
                      tag=TX_TAG, site='tencent', tier='tier0_api', soft=True)
    sina_raw = DC.fetch(sina_url, referer=SINA_REF, encoding='gbk', raw=True, retries=0,
                        tag=SINA_TAG, site='sina', tier='tier0_api', soft=True)
    tx = parse_tencent(tx_raw)
    quotes, fx = parse_sina(sina_raw)
    failures = []
    for site, tag in (('tencent', TX_TAG), ('sina', SINA_TAG)):
        fl = last_failure(tag)
        if fl and fl != 'ok':
            failures.append({'site': site, 'failure': fl})
    return {'tx_raw': tx_raw, 'sina_raw': sina_raw, 'tx': tx,
            'quotes': quotes, 'fx': fx, 'failures': failures,
            'stamp_raw': {'tencent_f30': [t.get('quote_raw')
                                          for t in list(tx.values())[:1]],
                          'sina_v30': [q.get('quote_raw')
                                       for q in list(quotes.values())[:1]]}}


def selfcheck_artifacts():
    """判据 2 的量具：spec §10 判据 2 点名的八件日更产物（五份 JSON + 三份 v7 PDF）的
    (mtime,size,sha1)。旁路跑一帧前后各调一次，两个字典必须全等——这比"我没写它们"可靠。
    路径逐个实测存在；缺件时值是 None，判据侧用 isinstance 兜，宁可红也不崩。"""
    targets = [DEEP_OUT, METRICS_OUT, v27.FRESH_PATH, v27.LEDGER_PATH,
               os.path.join(DATA, 'evolution_journal.json'),
               os.path.join(DATA, 'ah_share_coverage_audit_v27.pdf'),
               os.path.join(DATA, 'ah_share_data_collection_v7_report.pdf'),
               os.path.join(DATA, 'spring_festival_strategy_v7_report.pdf')]
    out = {}
    for p in targets:
        if not os.path.exists(p):
            out[os.path.basename(p)] = None
            continue
        st = os.stat(p)
        with open(p, 'rb') as fh:
            out[os.path.basename(p)] = [round(st.st_mtime, 3), st.st_size,
                                        hashlib.sha1(fh.read()).hexdigest()]
    return out


def capture_tick(tier='ramp', now=None, led_path=None, frames_path=None,
                 force_cadence=False):
    """一帧的全部动作：预算判定 → 两次调用 → 合并 → 报时自证 → 带锚现价 → 落帧落账。

    led_path/frames_path 只为验证器指向 tempfile 而存在（判据 6 的自噬：验证器每次跑
    都给两台主机各记 1 次调用，写进真台账会在灰度期把自己拦死）。生产调用一律不传。
    force_cadence 是 --once 的唯一特权：只越过 cadence 下限，不越过 per_site/total 上限、
    不越过熔断、不越过 stop_reason——那三条是预算与授权信号，手动运行没有理由绕过它们。
    started_ts 这里恒为 0（=不判进程存活上限）：process_cap 是循环的护栏，一次性的
    --once 没有"进程活了多久"这回事，真要用上限由台账里的 calls/total 拦。
    """
    caps, now = CAPS[tier], (now or dt.datetime.now())
    date8 = now.strftime('%Y%m%d')
    symbols = build_symbols()
    led = load_ledger(date8, caps, led_path)
    plan = tick_plan(led, caps, now.timestamp(), 0.0)
    forced = bool(force_cadence and plan['reason'] == 'cadence_floor')
    if not plan['allow'] and not forced:
        return {'status': 'blocked', 'reason': plan['reason'], 'seq': led['ticks'],
                'src_checked': plan['reason']}
    got = grab_frame(symbols)
    for site, tag in (('tencent', TX_TAG), ('sina', SINA_TAG)):
        if not any(e.get('tag') == tag for e in DC.API_LOG):
            continue
        if record_site_result(led, site,
                              not any(f['site'] == site for f in got['failures'])) == 'fuse':
            apply_retirement(led, site)
    if any(f['failure'] == 'compliance_block' for f in got['failures']):
        led['stop_reason'] = 'compliance_block'
    merged = merge_symbols(got['tx'], got['quotes'], got['fx'], symbols['expect'])
    # "请求了、两条通道却都没回这支"是 merge_symbols 看不见的出口：它只拿到回来的两个字典，
    # 没回来的代码既不在 symbols 也不在 unfilled_codes。不补这一刀，第 0 步的
    # `unfilled_codes == []` 就证不了 ETF 交易所位被通道接受（前置修正 H 那条）——一支被静默
    # 丢弃的标的会让它照样绿。请求清单在这里现成可得，所以补在这一层，不动 merge_symbols 的签名。
    for rc in {c for _, c in symbols['tx']} | {c for _, c in symbols['sina']}:
        if rc not in merged['symbols'] and rc not in merged['unfilled_codes']:
            merged['unfilled_codes'].append(rc)
    merged['unfilled_codes'].sort()
    tx_stamps = [t['quote_stamp'] for t in got['tx'].values() if t.get('quote_stamp')]
    sina_stamps = [q['quote_stamp'] for q in got['quotes'].values() if q.get('quote_stamp')]
    dec = decide_session(min(tx_stamps) if tx_stamps else None,
                         min(sina_stamps) if sina_stamps else None,
                         date8, now.strftime('%H:%M'), led, weekend=now.weekday() >= 5)
    status = dec['status']
    if got['failures'] and status == 'ok':
        status = 'degraded'
    if dec['disagreement']:
        led['stamp_disagreement'] = led.get('stamp_disagreement', 0) + 1
    if status in SKIPPED_STATUSES:
        led['skipped_ticks'] = led.get('skipped_ticks', 0) + 1
    with open(DEEP_OUT, encoding='utf-8') as _fd, open(METRICS_OUT, encoding='utf-8') as _fm:
        bands = derive_bands(json.load(_fd), json.load(_fm))   # 两只句柄先关掉再落帧：
        # 同一次 tick 随后要 os.replace 台账，Windows 上不关句柄会让那次 replace 抛 PermissionError
    for key, b in bands['bands'].items():
        b['price'] = (merged['symbols'].get(key.split('#')[0]) or {}).get('last')
    led['skipped_ticks'] = (led.get('skipped_ticks', 0)
                            + missing_frames(led, caps, now.timestamp()))
    led['session_date'] = dec['session_date'] or led.get('session_date')
    led['cadence_s'] = caps['cadence_s']
    record_tick(led, now.timestamp())
    row = {'ts_local': now.strftime('%Y-%m-%d %H:%M:%S'), 'date8': date8,
           'session_date': dec['session_date'], 'src_checked': dec['reason'],
           'seq': led['ticks'], 'fx_hkd_cny': merged['fx_hkd_cny'],
           'symbols': merged['symbols'],
           'calls': sum(led['calls_by_site'].values()),
           'ok': sum(led['ok_by_site'].values()),
           'failures': got['failures'], 'status': status,
           'stamp_disagreement': led['stamp_disagreement'],
           'band_anchors': band_row_view(bands['bands']),
           'band_notes': bands['notes'], 'band_window': bands['window'],
           'unfilled_codes': merged['unfilled_codes'],
           'unfilled_fields': merged['unfilled_fields'],
           'stamp_raw': got['stamp_raw'], 'cadence_s': caps['cadence_s'],
           'cadence_forced': forced}
    append_frame(row, frames_path)
    write_ledger(led, led_path)
    return row


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    tier = 'full' if '--tier-full' in argv else 'ramp'
    if '--once' in argv:
        row = capture_tick(tier=tier, force_cadence=True)
        if row['status'] == 'blocked':
            print('[拦下] %s —— 上限/熔断/停摆优先于 --once，这是正确结果，不去绕它'
                  % row['reason'])
            return 0
        print(json.dumps(row, ensure_ascii=False)[:ROW_PRINT_CHARS])
        print('[原始报时]', json.dumps(row['stamp_raw'], ensure_ascii=False))
        for key, b in row['band_anchors'].items():
            print(format_band(key, b, BAND_POLICY))
        for key, ns in (row['band_notes'] or {}).items():
            print('[带注]', key, '；'.join(ns))
        print('[窗口]', json.dumps(row['band_window'], ensure_ascii=False))
        print('[未采到]', row['unfilled_codes'], '[无OHLC证据]', row['unfilled_fields'])
        print('[不采]', build_symbols()['not_collected'])
        return 0
    return run_loop(tier)
```

行 schema 相对 spec §2 多出的五个键都是判据自己要求的，且没有一个属于禁入的信号名：`date8`（判据 7 要"每帧 session_date == 文件名日期"，不写文件名日期就没法离线核）、`stamp_raw`（§8 要求报时不一致时打印原始字节）、`band_notes` 与 `band_window`（§11.4 把 `band_anchors` 的键白名单钉死在五类坐标，注记和窗口期不能塞进带对象里，只能另立子对象）、`cadence_forced`（记这一帧是不是 `--once` 越过 cadence 下限打出来的——Task 10 的线上 cadence 判据要靠它把人工演练与循环帧分开，不记就会要么漏判要么把合法帧判成违规）。**不加第二个时间戳**：cadence 的线上判据从 `ts_local` 解析即可，多一个 `ts_ms` 就是多一把可能与 `ts_local` 打架的尺子。

带锚现价按 `key.split('#')[0]` 取标的代码——键是 Task 7 的 `代码#组名`，直接用整键去 `merged['symbols']` 里查永远查不到，`price` 会恒为 None，而 `format_band` 打印带内价时用的正是它。这是上一版计划里静默失效的一处。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `[78/78] 通过`。`transport_is_not_retried` 为假说明 `retries=0` 没生效（`fetch` 默认 2）。

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 旁路单帧采集与 --once 自检（含原始报时字节）"
```

---

## Task 9: 常驻循环、退出条件与重启安全

**Files:**
- Modify: `examples/collector_intraday_v28.py`
- Modify: `examples/test_intraday_isolation_v28.py`

**Interfaces:**
- Consumes: `capture_tick(tier, led_path, frames_path, **k)`、`tick_plan`、`load_ledger`/`write_ledger`、`MAX_SLEEP_S`、`random.uniform`
- Produces: `run_loop(tier='ramp', sleep=time.sleep, clock=dt.datetime.now, max_ticks=None, tick_fn=None, led_path=None, frames_path=None) -> int`（退出码：0 正常/自然退出，2 = `compliance_block` 硬停）；`STOP_AFTER_STATUS = ('non_trading_holiday', 'session_close_h')`

- [ ] **Step 1: 写失败的测试**

```python
# ============ 判据 U：循环时序（注入时钟与 sleep，不真等）============
# 每个用例一套 led_path/frames_path：共用台账会把上一个用例写下的 stop_reason /
# last_tick_ts 带进下一个，判据就变成"顺序依赖"而不是"循环的算术"。
_T9 = tempfile.mkdtemp(prefix='v28loop')
_pre_real_led = (os.path.exists(CI.LEDGER_PATH),
                 os.path.getsize(CI.LEDGER_PATH) if os.path.exists(CI.LEDGER_PATH) else -1,
                 os.stat(CI.LEDGER_PATH).st_mtime if os.path.exists(CI.LEDGER_PATH) else -1)


def _L9(name):
    return os.path.join(_T9, 'led_' + name + '.json'), os.path.join(_T9, 'f_' + name + '.jsonl')


class _Fake:
    def __init__(self):
        self.now = dt.datetime(2026, 11, 16, 9, 25)
        self.slept = []
        self.calls = 0
    def clock(self):
        return self.now
    def sleep(self, s):
        self.slept.append(s)
        self.now = self.now + dt.timedelta(seconds=s)
        self.calls += 1


_L9a, _F9a = _L9('a')
_f = _Fake()
_rc = CI.run_loop(tier='ramp', sleep=_f.sleep, clock=_f.clock, max_ticks=3,
                  led_path=_L9a, frames_path=_F9a,
                  tick_fn=lambda **k: {'status': 'ok', 'session_date': '20261116',
                                       'band_anchors': {}, 'unfilled_codes': [],
                                       'stamp_raw': {}, 'src_checked': 'ok', 'seq': 1})
V['loop_does_the_arithmetic_of_the_day'] = (_rc == 0 and _f.calls == 2)
V['loop_sleeps_the_cadence_not_the_clock_drift'] = (
    all(s >= CI.CAPS['ramp']['cadence_s'] * 0.8 for s in _f.slept))
_L9b, _F9b = _L9('b')
_f2 = _Fake()
_f2.now = dt.datetime(2026, 11, 14, 10, 0)                       # 周六
_rc2 = CI.run_loop(tier='ramp', sleep=_f2.sleep, clock=_f2.clock, max_ticks=99,
                   led_path=_L9b, frames_path=_F9b,
                   tick_fn=lambda **k: {'status': 'non_trading_holiday',
                                        'session_date': None, 'band_anchors': {},
                                        'unfilled_codes': [], 'stamp_raw': {},
                                        'src_checked': 'weekend', 'seq': 1})
V['weekend_exits_without_a_tick'] = (
    _rc2 == 0 and _f2.calls == 0 and not os.path.exists(_F9b)
    and json.load(open(_L9b, encoding='utf-8'))['stop_reason'] == 'weekend')
_L9c, _F9c = _L9('c')
_f3 = _Fake()
_rc3 = CI.run_loop(tier='ramp', sleep=_f3.sleep, clock=_f3.clock, max_ticks=99,
                   led_path=_L9c, frames_path=_F9c,
                   tick_fn=lambda **k: {'status': 'session_close_h', 'session_date': '20261116',
                                        'band_anchors': {}, 'unfilled_codes': [],
                                        'stamp_raw': {}, 'src_checked': 'session_close_h',
                                        'seq': 1})
V['close_of_both_sessions_exits'] = (_rc3 == 0 and _f3.calls == 0)
_L9d, _F9d = _L9('d')
_f4 = _Fake()
_rc4 = CI.run_loop(tier='ramp', sleep=_f4.sleep, clock=_f4.clock, max_ticks=99,
                   led_path=_L9d, frames_path=_F9d,
                   tick_fn=lambda **k: {'status': 'ok', 'session_date': '20261116',
                                        'band_anchors': {}, 'unfilled_codes': [],
                                        'stamp_raw': {}, 'src_checked': 'ok', 'seq': 1,
                                        'stop_reason': 'compliance_block'})
V['compliance_block_hard_stops'] = (_rc4 == 2 and _f4.calls == 0)
_post_real_led = (os.path.exists(CI.LEDGER_PATH),
                  os.path.getsize(CI.LEDGER_PATH) if os.path.exists(CI.LEDGER_PATH) else -1,
                  os.stat(CI.LEDGER_PATH).st_mtime if os.path.exists(CI.LEDGER_PATH) else -1)
V['loop_never_touches_the_real_ledger'] = (_pre_real_led == _post_real_led)
```

`weekend_exits_without_a_tick` 是改名兼加严：上一版叫 `..._after_two_calls` 而断言的是 `calls == 0`，名字与判据互相矛盾——读代码的人会以为周末允许两次调用。现在除了零次 sleep，还断言**没有帧文件**（`not os.path.exists(_F9b)`）和台账里确实落了 `stop_reason='weekend'`：这条 stop_reason 必须存在，否则进程周一起不来时会把周末当交易日重打。`close_of_both_sessions_exits` 从 `<= 1` 收到 `== 0`：窗尾判定发生在发帧**之后**、sleep **之前**，所以正确的循环一次都不该睡。`loop_never_touches_the_real_ledger` 是这几条用例的地基：验证器四个用例都会走 `write_ledger` 分支（周末、窗尾、compliance），若 `run_loop` 没有 `led_path` 参数，它们会往 `data/intraday_ledger.json` 里留下 `stop_reason`，而 `tick_plan` 对任何 stop_reason 都返回 allow=False——**灰度期第一天就被自己的验证器停摆**。

- [ ] **Step 2: 跑测试确认失败**

Expected: `AttributeError: ... has no attribute 'run_loop'`

- [ ] **Step 3: 写实现**

```python
STOP_AFTER_STATUS = ('non_trading_holiday', 'session_close_h')


def run_loop(tier='ramp', sleep=time.sleep, clock=dt.datetime.now, max_ticks=None,
             tick_fn=None, led_path=None, frames_path=None):
    """进程自持到收盘：帧由进程发，cron 每天只起这一个 python。

    重启安全：cadence 判据来自台账的 last_tick_ts，不是内存；断帧由 capture_tick 记
    skipped_ticks，不回补（历史分钟数据不可得，回补即编造）。
    led_path/frames_path 同 capture_tick：验证器必须把循环写向 tempfile——周末分支与上限
    分支都会 write_ledger，落在真台账上就留下一条 stop_reason='weekend'，而 tick_plan 对
    任何 stop_reason 都返回 allow=False：验证器会把之后的每一个交易日都拦死。
    """
    caps = CAPS[tier]
    tick = tick_fn or (lambda **k: capture_tick(tier=tier, led_path=led_path,
                                                frames_path=frames_path, **k))
    started = time.time()
    done = 0
    while True:
        now = clock()
        date8 = now.strftime('%Y%m%d')
        led = load_ledger(date8, caps, led_path)
        if led.get('stop_reason') == 'compliance_block':
            print('[compliance_block] 硬停：整进程退出，登记不补齐（授权信号不可绕过）')
            return 2
        plan = tick_plan(led, caps, now.timestamp(), started)
        if not plan['allow']:
            if plan['reason'] in ('process_cap', 'total_cap') or str(
                    plan['reason'] or '').startswith(('fuse', 'per_site_cap',
                                                      'all_sites_dead', 'weekend',
                                                      'ledger_unreadable')):   # 台账读不动也要退出：不在列表里就是 sleep(0) 的热自旋
                led['stop_reason'] = led.get('stop_reason') or plan['reason']
                write_ledger(led, led_path)
                print('[退出] %s → 停摆原因 %s' % (now.strftime('%H:%M'), plan['reason']))
                return 0
            sleep(min(plan['wait_s'], MAX_SLEEP_S))
            continue
        if now.weekday() >= 5:
            led['non_trading'] = True
            led['stop_reason'] = 'weekend'
            write_ledger(led, led_path)
            print('[跳过] 周末不发请求（判据来自日历，请求由载荷自证留给交易日第一帧）')
            return 0
        row = tick()
        led = load_ledger(date8, caps, led_path)
        if led.get('stop_reason') == 'compliance_block' or (
                row.get('stop_reason') == 'compliance_block'):
            print('[compliance_block] 硬停：本帧即退出，不等到下一轮')
            return 2
        done += 1
        print('[tick %s] %s 状态=%s 调用=%s 熔断计数=%s 断帧=%s' % (
            row['seq'], now.strftime('%H:%M'), row['status'], led.get('calls_by_site'),
            led.get('consecutive_fuse_by_site'), led.get('skipped_ticks')))
        for key, b in (row.get('band_anchors') or {}).items():
            print(format_band(key, b, BAND_POLICY))
        if row.get('status') in STOP_AFTER_STATUS:
            led['stop_reason'] = row['status']
            write_ledger(led, led_path)
            print('[退出] %s → 全天只花两次调用即确认，不重打' % row['status'])
            return 0
        if max_ticks is not None and done >= max_ticks:
            return 0
        sleep(caps['cadence_s'] + random.uniform(-caps['jitter_s'], caps['jitter_s']))
```

`row = tick()` 之后立刻重读台账是必须的，不是风格问题：`capture_tick` 刚刚把 `ticks/last_tick_ts/calls_by_site/skipped_ticks` 写进台账，而循环手里还握着发帧**之前** load 的那份旧副本；拿它去 `write_ledger` 会把刚记下的那一帧全部抹掉——退出分支（`stop_reason = row['status']`）恰好是最常走的那条，所以这个覆盖每天必然发生一次。周末分支也在 `write_ledger` 前把 `'weekend'` 加进 `tick_plan` 的停摆前缀列表：上一版靠 `now.weekday()` 分支挡住重跑，但那是**这一轮**的判断，进程被重启后台账里的 `stop_reason='weekend'` 会走进 `not plan['allow']` 分支，不在列表里就变成 `sleep(wait_s=0)` 的死循环。

- [ ] **Step 4: 跑测试确认通过**

Expected: `[84/84] 通过`

- [ ] **Step 5: 提交**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "feat(jd-scraper): v2.8 旁路常驻循环与退出条件"
```

---

## Task 10: 第 0 步验收（真实单帧 + 与上一轮数字如实对照）

**Files:**
- Modify: `examples/test_intraday_isolation_v28.py`（追加线上判据 4 条 + 注入判据 1 条 + 计数钉）
- Modify: `examples/collector_intraday_v28.py`（Ruling 37：capture_tick 取数后 try/finally 落账，闭合 task-8-review I3）
- Create: `data/intraday/YYYYMMDD.jsonl`（验收产物，运行时生成，不提交）

**Interfaces:**
- Consumes: `main(['--once'])`
- Produces: 判据 9 的线上半边；第 0 步验收记录（打印，人工核对）

- [ ] **Step 1: 写失败的测试（线上判据，先看它缺产物）**

```python
_ROWS = []
if os.path.isdir(CI.FRAME_DIR):
    for fn in sorted(os.listdir(CI.FRAME_DIR)):
        if fn.endswith('.jsonl'):
            _ROWS += [json.loads(l) for l in
                      open(os.path.join(CI.FRAME_DIR, fn), encoding='utf-8') if l.strip()]
_last = _ROWS[-1] if _ROWS else {}
V['gbk_ok_and_symbols_complete'] = (
    len(_ROWS) > 0
    and sum(1 for c, r in (_last.get('symbols') or {}).items()
            if c.startswith(('sh', 'sz', 'hk'))) >= 1
    and _last.get('unfilled_codes') == []
    and all((r.get('last') or 0) > 0 for r in (_last.get('symbols') or {}).values()))
V['online_frame_stamp_matches_filename'] = (
    all(r['session_date'] == r['date8'] or r.get('status') in
        ('non_trading_holiday', 'stamp_unparsable')
        for r in _ROWS if r.get('date8')))


def _ts_of(r):
    return dt.datetime.strptime(r['ts_local'], '%Y-%m-%d %H:%M:%S').timestamp()


_by_day = {}
for _r in _ROWS:
    if _r.get('ts_local') and _r.get('date8') and not _r.get('cadence_forced'):
        _by_day.setdefault(_r['date8'], []).append(_ts_of(_r))
_gaps = [b - a for _seq in _by_day.values() for a, b in zip(_seq, _seq[1:])]
V['online_cadence_floor_respected'] = (
    len(_gaps) == 0 or all(g >= CI.CAPS['ramp']['cadence_s'] * 0.8 for g in _gaps))
V['forced_frames_are_marked_and_excluded'] = (
    all('cadence_forced' in r and r.get('ts_local') and r.get('date8') for r in _ROWS)
    and sum(len(_v) for _v in _by_day.values())
    == sum(1 for r in _ROWS if not r['cadence_forced']))

# ---- Ruling 37 注入判据：取数后任何异常都不得丢预算记账（task-8-review I3）----
# 灰度期最重约束是合规面：calls_by_site 丢记账 = 重试可突破 per_site=8/total=16。
# socket shim 下 capture_tick 走完整路径（判据 8 已证），在 append_frame 注入 OSError，
# 断言异常之后台账仍记下了两站各 1 次调用。补丁前此判据必红（异常直接穿透，台账不落盘）。
_T10F = tempfile.mkdtemp(prefix='v28finally')
_L10F = os.path.join(_T10F, 'led.json')
_F10F = os.path.join(_T10F, 'f.jsonl')
_orig_append = CI.append_frame


def _append_boom(row, path=None):
    raise OSError('injected: frame disk full')


CI.append_frame = _append_boom
try:
    try:
        CI.capture_tick(tier='ramp', now=dt.datetime(2026, 11, 16, 10, 0),
                        led_path=_L10F, frames_path=_F10F)
    except OSError:
        pass
finally:
    CI.append_frame = _orig_append
V['ledger_written_even_if_frame_append_fails'] = (
    os.path.exists(_L10F)
    and json.load(open(_L10F, encoding='utf-8'))['calls_by_site'] == {'tencent': 1, 'sina': 1})

EXPECTED_JUDGEMENTS = 93      # Task 1–10 追加的判据总数，与验收行 `[93/93]` 同数（92 条实现 + 这条计数钉）
                              # Ruling 35：Task 9 修复轮 1 追加 3 条（84→87），级联 89→92
                              # Ruling 37/38/39：Task 10 追加 4 线上 + 1 注入 + 1 计数钉（87+6=93）
V['verifier_judgement_count_pinned'] = (len(V) + 1 == EXPECTED_JUDGEMENTS)   # +1：本条此刻还没进 V——
                                                           # 写成 len(V) == 92 就永远差一条，判据自己红给自己
```

最后一条不是凑数：epilogue 打的是 `[n_ok/len(V)]`，分母是**运行时数出来的**，所以某一段追加代码整体没落地（复制漏了、`n_ok =` 锚点找错、键名被后一段覆盖）时，屏幕上仍可能是 `[3/3] 通过`。把总数钉死，任何一次静默漏追加都会红在这一条上，而不是红在一个可能被读成"还没跑线上判据"的细节上。代价是今后再加判据必须同时改 `EXPECTED_JUDGEMENTS` ——这个连带改动正是有意的。

时间从 `ts_local` 解析，不另存 `ts_ms`：一行里两个时间戳迟早会互不相等，那时候要判的是"哪一个说了算"，而这正是本任务禁止的那种第二把尺子。`cadence_forced` 的过滤也不是放宽判据——`--once` 是人工演练，它越过的只是 cadence 下限（预算、熔断、停摆照旧拦），把它的帧混进循环帧里算间隔，等于要求人工演练也遵守自动节奏；被判的是**循环帧之间**的间隔。`forced_frames_are_marked_and_excluded` 把这件事钉死：每一帧都必须带这个键，且被排除出间隔计算的帧数必须**恰好等于**打了标记的帧数——不然任何一次 `--once` 都能悄悄造出一帧不受 cadence 判据约束、又看不出来的数据。

- [ ] **Step 2: 跑测试确认它按预期失败**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `gbk_ok_and_symbols_complete: false`（还没有真实帧）且 `ledger_written_even_if_frame_append_fails: false`（try/finally 补丁还没打），退出码非零——这正是本任务的靶。

- [ ] **Step 3: Ruling 37 补丁——capture_tick 取数后 try/finally 落账**

`collector_intraday_v28.py` 的 `capture_tick`（605094f 版 664-740 行）：`grab_frame` 之后到 `write_ledger` 之间任何异常（`derive_bands` 遇半截 JSON、`append_frame` 写盘失败）都会丢 `calls_by_site` 记账。修法三步，逐字执行：

1. 在 `    got = grab_frame(symbols)`（684 行）之后插入一行 `    try:`；
2. 原 685–738 行（自 `    for site, tag in (('tencent', TX_TAG), ('sina', SINA_TAG)):` 起，至 `    append_frame(row, frames_path)` 止）整体缩进 +4 空格，内容一字不改；
3. 原 739 行 `    write_ledger(led, led_path)` 替换为：

```python
    finally:
        write_ledger(led, led_path)
```

改完的头尾形态（中间段原样缩进，不重复抄）：

```python
    got = grab_frame(symbols)
    try:
        for site, tag in (('tencent', TX_TAG), ('sina', SINA_TAG)):
            ...
        append_frame(row, frames_path)
    finally:
        write_ledger(led, led_path)
    return row
```

`return row` 留在 try/finally 之外；681-683 行的 blocked 早退路径在 `grab_frame` 之前，不动——没取数就没有记账，也没有落账义务。成功路径只在 finally 写一次台账，不双写。

- [ ] **Step 4: 真跑一帧**

Run（运行当日若已收盘或尚未开盘，取到的是收线/昨收帧，正好当解析基线；两站报时若是上一交易日，`status` 为 `non_trading_holiday` 属预期——`online_frame_stamp_matches_filename` 已放行该状态，这正是 Step 5 要回答的问题）：

```bash
cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python collector_intraday_v28.py --once
```

Expected 屏幕上有六件事，逐条核对并记进验收报告（提交信息按 Step 7 逐字单行，Ruling 39）：
1. `[原始报时]` 两站原始串——确认 `stamp8` 是否成立（spec §8.1 的实测确认点）；
2. `[未采到] []`——若非空，说明腾讯/新浪**不接受**我们拼出的这个形态，而不是"交易所位猜错了"（交易所位已由 `etf_exchange_bit_matches_collected_secids` 离线对过 `v25.ETF_POOL` 的 secid 市场位）。按 spec §9.1 的处置是**改 `etf_prefix` 或键名规则**后重跑，不是放过这帧；如果改完仍空不了，那就是"该 host 不提供这支代码"，登记为不可得。这里**不会**是新浪 `b_rt_*`：那两条空形式根本不进请求表（前置修正 H），它们的位置在 `[无OHLC证据]` 里；
3. `[无OHLC证据]` = **10 支**：`hkHSI hkHSTECH` 两支指数（唯一试过的新浪形式实测回空串）+ 8 支 `hk0xxxx` 个股（`SERIES` 里 `sina_sym` 为 None）。这是前置修正 D 与 H 登记的已知缺口，不是解析器漏了字段；
4. `[不采] ['可转债ETF/指数化工具(中证转债)']`（恰一条）；
5. **八组**带锚输出，编写计划时实测的结构是 3 行 `[带外]`（神华H 年带极差约 5.5%、腾讯 PE 档约 16.7%、腾讯右侧带约 5.7%）+ 5 行 `[坐标]`（腾讯失效位、旭创 σ门/成本门/资金门/失效位），**没有一行 `[带内]`**——按 §11.0 的收敛阈值 3%，当前没有任何一把带真的收敛，屏幕上就该是"列锚、不成带"。若这次跑出了 `[带内]`，先怀疑 `CONVERGE_MAX_SPREAD` 被改松或锚被算重了，再怀疑行情；每组的 `[带注]` 也要逐条读，`陈旧证据 flow window=...` 与 `非实时` 那两条必须在（G3 的资金门证据是日级累计，把它当实时读就是虚标）；`[窗口]` 打印 `year_price_history.window` 的 `begin/end/requested_bars/calendar_cap/unclosed_bars_dropped` 五项，`unclosed_bars_dropped` 必须是 0（日更产物来自已收盘的交易日；若运行当日日更尚未跑，窗口仍以最近收线日为准）；
6. 全部判据名与 `[n/m]` 计数。

上一轮口头报给你的四个数字与本次重算值的差异**如实列出**，不解释成"优化"——它们已随 11-16 收线过期，这正是 spec §11 把带锚改成派生的原因。这四个数字只写在这里（供人工对照）而**不写进任何代码**：判据 11 的扫描器会因代码里的价格数字失败，判据 12 的子串黑名单会连它藏在字符串里的形态一起拦下；把它们抄进实现就是第二把尺子。

- [ ] **Step 5: 09:25 首帧报时新鲜度离线重放（task-9-review 运营警示，必测）**

灰度由 cron 09:25 启动常驻进程。若开盘前腾讯/新浪回的仍是上一交易日报时，`decide_session` 两站皆陈旧即判 `non_trading_holiday`，`run_loop` 据此**退出全天**。用 Step 4 真帧里的原始报时字节做离线重放，回答"09:25 的首帧会不会全天退出"。重放是临时脚本，**不写进两个 py 文件**（`decide_session`/`stamp8` 是纯函数，不联网）：

```bash
cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python - <<'PY'
import glob, json
import collector_intraday_v28 as CI
fn = sorted(glob.glob('../data/intraday/*.jsonl'))[-1]
row = [json.loads(l) for l in open(fn, encoding='utf-8') if l.strip()][-1]
raw = row['stamp_raw']
tx = [CI.stamp8(s) for s in raw['tencent_f30'] if s]
sn = [CI.stamp8(s) for s in raw['sina_v30'] if s]
dec = CI.decide_session(min(tx) if tx else None, min(sn) if sn else None,
                        row['date8'], '09:25', {}, weekend=False)
print('[09:25 重放]', json.dumps(dec, ensure_ascii=False))
PY
```

结论如实写进报告：`status` 为 `non_trading_holiday`（reason `stale:...`）即证实首帧会全天退出；为 `ok` 则无此虞。**缓解方案（如开盘前陈旧报时改等待而非终态）不在本任务实现**，留 Task 11 派发前由控制席裁定。注意重放用的是验收帧的报时——若验收在盘后/盘前跑，报时本就是昨收，重放结果只证明"陈旧报时会触发终态"这条机制，09:25 当时报时是否已翻当日仍须灰度首日实测确认，报告里把这两层分开说。

- [ ] **Step 6: 再跑验证器确认全绿**

Run: `cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python test_intraday_isolation_v28.py`
Expected: `[93/93] 通过`，退出码 0

- [ ] **Step 7: 提交（只提交两个 py，不提交运行时产物）**

```bash
git add jd-scraper/examples/collector_intraday_v28.py jd-scraper/examples/test_intraday_isolation_v28.py
git commit -m "fix(jd-scraper): v2.8 预算记账 try/finally 补丁与第 0 步验收判据（真实帧收线）"
```

`data/intraday/*.jsonl` 与 `data/intraday_ledger.json` **保持未跟踪**：它们是证据不是源码，且 `data/` 下已有 115 个被跟踪文件，混进去会让"旁路产物不被链路读取"这条判据将来难以用 git 状态核对。**不得 `git add data/intraday*` 或 `git add -A`**（Ruling 36：不加 .gitignore，靠提交纪律兜底）。

---

## Task 11: 灰度升档前置与 cron 注册（需用户批准）

**Files:**
- Create: 无新文件
- Modify: 无（cron 是 Qoder 侧调度状态，不在仓库）

**Interfaces:**
- Consumes: Task 10 的全绿结果 + 连续 3 个交易日 `data/intraday/*.jsonl`
- Produces: 一条 Qoder cron（`25 9 * * 1-5`，Asia/Shanghai），第 1 步观察表

- [ ] **Step 1: 核对升档前置（四条全中才允许第 1 步）**

```bash
cd /d/tongyi/jd-scraper/data && PYTHONIOENCODING=utf-8 python - <<'PY'
import glob, json, os
rows=[]
for p in sorted(glob.glob('intraday/*.jsonl')):
    rows += [json.loads(l) for l in open(p, encoding='utf-8') if l.strip()]
days=sorted({r['date8'] for r in rows if r.get('status') in ('ok','degraded')})
led=json.load(open('intraday_ledger.json', encoding='utf-8'))
print('交易日数=%d 要求>=3' % len(days), days)
print('calls_by_site', led.get('calls_by_site'), 'ok_by_site', led.get('ok_by_site'))
print('熔断次数', led.get('consecutive_fuse_by_site'), 'stamp_disagreement 累计', led.get('stamp_disagreement'))
print('每站成功率', {s: round(led['ok_by_site'].get(s,0)/max(1, led['calls_by_site'].get(s,0)), 4)
                   for s in led.get('calls_by_site',{})})
PY
```

Expected 四项：判据全绿 **且** 两站 `ok/calls == 1.0` **且** 零熔断 **且** `stamp_disagreement == 0`。
第三条不齐就在灰度期停住继续观察（灰度本身不是错误）；`stamp_disagreement` 非零属 spec §8.1 的自检失败——
说明我对某一站报时字段的理解仍然错，**不得带病升速**，处置是回到 Task 3 改解析而不是调判据。

- [ ] **Step 2: 向用户申请注册 cron（唯一需要批准的写操作）**

注册内容逐字如下，不做任何"顺手"扩展：

```
name:   v2.8 盘中旁路快照（仅拉起常驻进程）
cron:   25 9 * * 1-5
tz:     Asia/Shanghai
cwd:    D:/tongyi/jd-scraper/examples
prompt: 执行 `PYTHONIOENCODING=utf-8 python collector_intraday_v28.py` 一次即可。
        不要新写采集逻辑，不要修改任何源文件，不要重试。
        进程自己会打印 [tick …] 并在收盘后退出；若打印 [跳过]/[退出] 属正确结果，
        不要为了"让它跑起来"绕过幂等护栏重打。
```

理由与代价逐字来自 spec §6/§7：每天 1 次模型会话（`*/5` 等于每天 78 个 agent 会话）；灰度期日上限 16 次调用。
未经批准不注册（共享调度状态），也不改用其他执行体。

- [ ] **Step 3: 观察期与升第 2 步**

3 个交易日 ×60 分钟后，把 `main` 的 `--tier-full` 传给 cron（同一条 cron，只改命令行参数），
并按 spec §13 扩 H 窗到 `SESSION_TAIL_H`。这一步不需要重新设计：`CAPS['full']` 已写死。

- [ ] **Step 4: 退役演练（不实际触发，验证判据能表达它）**

```bash
cd /d/tongyi/jd-scraper/examples && PYTHONIOENCODING=utf-8 python - <<'PY'
import sys; sys.path.insert(0,'D:/tongyi/jd-scraper/examples')
import collector_intraday_v28 as CI
led = CI.load_ledger('19991231', CI.CAPS['ramp'])
for d in range(6):
    for _ in range(3):
        CI.record_site_result(led, 'tencent', False)
    led['fuse_days_by_site']['tencent'] = d + 1
    CI.apply_retirement(led, 'tencent')
    led['consecutive_fuse_by_site']['tencent'] = 0
    print('第%d个熔断交易日后 retired_site=%s stop_reason=%s'
          % (d + 1, led.get('retired_site'), led.get('stop_reason')))
PY
```
Expected: 第 2 个打印 `retired_site=tencent`；两站皆熔断时 `tick_plan` 给 `all_sites_dead`，
ledger 保留作不可得证据。旁路属可选功能，出问题直接关，不影响日更链路一个字。

- [ ] **Step 5: 提交文档（需用户批准，上一轮问了未答）**

```bash
git add jd-scraper/docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md jd-scraper/docs/superpowers/plans/2026-11-16-intraday-sidechannel.md
git commit -m "docs(jd-scraper): v2.8 盘中旁路设计与实施计划"
```
用户不批准则跳过——spec/plan 留作本地文件，不影响任何判据。

---

## Self-Review（写完后逐条对照 spec 的结果）

**Spec 覆盖**：§1 三护栏（不改，正文无任何一处碰它们）｜§2 目标（Task 8 行 schema + Task 9 自持退出）｜§3 负面清单 7 条（判据 1/2/3/4/8 + Global Constraints + Task 10 Step 5 的不提交）｜§4 两通道与字段索引（Task 3）｜§5 放弃项（`grab_frame` 只有两个 URL，判据 4 主动验）｜§6 执行体/ledger/退出/幂等（Task 9，`skipped_ticks` 不回补）｜§7 预算表逐字（Task 6 `CAPS`，判据 5/6/10）｜§8 `stamp8` + 五条判据 + 较早者 + 不一致计数（Task 5，判据 7）｜§9 产物与原子写 + 不复用 `save_ledger`（Task 4）｜§9.1 标的派生与 29/20 计数（Task 2，前置修正 H 把新浪侧从 spec 的 22 改为实测的 20）｜§10 十二条逐条落位见下段｜§11.0-11.5（Task 7）｜§12 映射表（`grab_frame` 的 failures 采集 + Task 9 的 `compliance_block` 硬停 + `retries=0`）｜§13 三步（Task 10/11）｜§14 交付物（两文件 + 产物 + cron，现有文件修改 0）｜§15 风险 1/2/3/4/5（分别由 Task 6 上限、前置修正 D、`amount_yi` 累计口径注、Task 7 派生、`skipped_ticks`）。

**占位符扫描**：无 TBD/TODO，无"落地时记得删"的草稿残留（前一轮点名的两处——Task 5 里 `pass` 占位的分支、Task 7 里 `if False else` 的写法——已在核对中直接改写成可跑形态）。每个代码步给的都是可直接粘贴的实现。

**spec §10 十二条的名字落位**（写这一段前逐个 grep 过，之前那句"名字逐个照 spec 表"是不成立的）：
逐字同名 8 条——1 `daily_chain_never_reads_intraday`、2 `daily_artifacts_untouched`、3 `call_ledger_not_polluted`、4 `push2_never_called`、8 `no_signal_emitted`（Task 8）；9 `gbk_ok_and_symbols_complete`（Task 10）；10 `fuse_stops_same_day`（Task 6）；11 `trigger_bands_derived_not_typed`（Task 7）。
拆改名 4 条，每条都是把 spec 的一行拆成"拦下"与"放行"两半（只测一半等于没测）——
5 `cadence_floor_respected` → Task 6 `cadence_floor_blocks_early_tick` + `cadence_floor_allows_after_it` + Task 10 `online_cadence_floor_respected`；
6 `per_site_daily_cap` → Task 6 `per_site_cap_blocks_before_the_call` + `total_cap_blocks_before_the_call`（多了总站上限，收紧）；
7 `session_date_self_evidenced` → Task 5 `session_ok_when_either_stamp_is_today` + `session_earlier_of_two_stamps_wins` + Task 10 `online_frame_stamp_matches_filename`；
12 `trigger_bands_window_is_closed_session` → Task 7 `window_is_read_verbatim_not_typed` + `band_window_equals_runtime_window`。
判据 3 另有一处口径修正：spec 写 `call_ledger_v27.total_calls`，仓库实测键名是 `total/ok/committed`（`analyze_v27.py:58-61`），验证器按实测键名取。

**类型一致性**：`stamp8 -> str|None`（Task 1 定义，Task 3/5/8 同签名）；`build_symbols()` 返回键 `tx/sina/fx/not_collected/allocations_items/expect` 在 Task 2 定义、Task 4 `merge_symbols(…, expect)` 与 Task 8 `grab_frame(symbols)` 消费一致；`decide_session()` 的四键返回在 Task 5 定义、Task 8 消费；`tick_plan` 的 `{'allow','wait_s','reason'}` 在 Task 6 定义、Task 8/9 消费；`derive_bands(deep, metrics)` 返回 `{'window','bands','notes'}`，`bands['代码#组名']` 的七键（`price/lo/hi/anchors/spread/converged/notes`）与 Task 7/8 判据的读取一致；落到帧行时经 `band_row_view` 投影，只剩 §11.4 白名单 `BAND_ROW_KEYS` 五类键，注记与窗口期另立 `band_notes`/`band_window`；`format_band(key, b, band_policy=None)` 三参在 Task 7 定义、Task 8/9 逐字以 `format_band(key, b, BAND_POLICY)` 调用，`price` 一律经 `fmt_price` 过（None → `缺失`，否则 `.2f` 会在 append 之后抛 TypeError 打死常驻循环）；`capture_tick(tier, now, led_path, frames_path, force_cadence)` 与 `run_loop(tier, sleep, clock, max_ticks, tick_fn, led_path, frames_path)` 的注入点全为验证器服务，Task 9 的假 sleep/clock/tick_fn 与临时 led/frames 路径用的正是这些参数名。**`led_path`/`frames_path` 不是装饰**：没有它们，周末分支会把 `stop_reason='weekend'` 写进真实台账，而 `tick_plan` 见到任何 `stop_reason` 就放行不了——第二天开盘自我停摆，且 `daily_artifacts_untouched` 会因为它真写了盘而红。

**已知遗留（不在本计划内解决，如实登记）**：
1. 腾讯 `f[30]` 的精确位数/分隔符仍未证实——spec 拒绝靠推理定死，交第 0 步原始字节（Task 10 Step 3 第 1 项）。
2. 新浪 `b_rt_hsi`/`b_rt_hkHSTECH` 已由前置修正 H 排除在请求表外（probe 自己的产物 `finance_api_probe_20261109.json` 记着两条载荷都是空串）。仍未证实的是那次观测的时效性——它是 2026-11-09 的单次探针。若灰度期出现非空载荷，处置是给 `parse_sina` 加一条 `b_rt_` 分支并**在同一任务里补判据**，不是放宽判据，也不是把新浪计数从 20 悄悄改回 spec 的 22。
3. ETF 的**交易所位**已被仓库自有证据闭合（`finance_deep_collector_v25.py:39` 的 `ETF_POOL` secid 市场位 + `finance_deep_collector.py:339-341` 的 `sh↔1`/`sz↔0` 同现记录，由 Task 2 的 `etf_exchange_bit_matches_collected_secids` 离线对账）。仍未闭合的是**腾讯/新浪是否接受 `sh510300` 这类形态**——仓库里没有任何一条成功的腾讯/新浪 ETF 调用可查，只有第 0 步的 `unfilled_codes == []` 能证（Task 10 Step 3 第 2 项）。
4. H 股日频双源互验仍不成立（spec §15.2）：旁路新增的是腾讯实时源，不得据此宣称 H 股已双源。
5. 判据 11 的扫描器会先摘掉字符串字面量与 docstring（不摘就会把 `'{lo:.2f}'` 这类模板说明符判成写死的数字），所以"把带锚抄进一个字符串"这一形态它看不见。兜底是判据 12 那条**全文件含字符串**的原始子串黑名单（`243/247/1.247/42.0/42.88/377.6/550/448.0`）——但它只覆盖已知旧尺子，不覆盖未来新抄的数字。彻底闭合要做"数字→来源"的血缘追踪，超出本轮范围。
6. Task 11 注册的 cron 命令行不含 `--once`（`--once` 越过 cadence 下限，是第 0 步基线帧的唯一特权）。这一点靠 Task 11 第 2 步的逐字比对，**没有自动判据**：参数选择不是代码属性，源码扫描看不见它。
7. Task 1 的 `stamp8` 判据只验"数字不足 8 位"，其名字容易被读成"能识别非法日期"：`stamp8('000000001')` 返回 `'00000000'`。该值与今天不等，会走 `non_trading`/早停分支——是 fail-safe（宁可停一天）而不是造一个像样的日期，但它确实不是"解析失败"。闭合靠 Task 5 的 session 判据真的做日期比较（计划已这么写），终检再复查判据名与断言是否匹配。
