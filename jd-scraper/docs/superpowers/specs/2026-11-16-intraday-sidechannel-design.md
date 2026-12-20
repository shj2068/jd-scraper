# 盘中旁路快照通道设计（intraday side-channel）

日期：2026-11-16　状态：待用户审阅　分类：architectural
授权来源：用户 2026-11-16 指令"请开启交易日实时抓取数据系统"，并在看到三道护栏后选定
"按第三条出盘中旁路快照的设计"，随后确认三项决策：执行体＝每天 09:25 一条 Qoder cron 拉常驻进程；
灰度＝60 分钟 ×3 日再降 5 分钟；盯触发位＝要。

---

## 1. 问题与既有约束

现有链路只在**已收盘交易日**语义下工作，且这一语义被三道写死的护栏守着：

| 护栏 | 位置 | 作用 |
|---|---|---|
| 源头截半蜡烛 | `finance_deep_collector_v27.py:108-120` `_last_closed_session()` | 15:00 前目标收盘日钳回昨天 |
| 年尺度信号必须用已收盘那根 | `analyze_v27.py:715` `unclosed_bar_excluded` | 140 项确定性验证器之一 |
| 限速主机不绕过 | `finance_deep_collector_v27.py:1149` `push2his_not_circumvented`（≤1 次/轮） | push2/push2his 对本机主机级限速 |

因此"实时抓取"**不能**接进九段链路：任何让盘中价流入 `analyze_v27` 的改动都会命中第二道护栏，
把 v2.12 刚修完的"73 分钟半蜡烛当成 S23 当前收盘"重新放回去。本设计是一条**物理隔离的旁路**。

## 2. 目标

交易日盘中产出 append-only 快照序列，供人工观察与触发位提醒：价、涨跌幅、日内高低、成交额、
HKDCNY 即期；进程自持到收盘自动退出；全部调用计入独立台账。

## 3. 非目标（负面清单，由 §10 判据强制，不靠自觉）

1. 不进 `PIPELINE`、不进 `GATE_STAGES`、不参与棘轮
2. 不写 `evolution_journal.json`（采集层运行记录会让报告封面把旁路误当设计判定）
3. 不修改任何现有文件；产物不被任何现有脚本读取
4. 不产出 `signal/weight/score/adj/ratchet` 语义的键
5. 不改 `_last_closed_session()`、`CLOSE_HOUR`、`unclosed_bar_excluded`
6. 不做盘中资金流（见 §5）
7. 不做整站翻页、不做并发、不做端点猜测

## 4. 通道（只复用本仓库已有成功证据的端点与字段索引）

### 4.1 腾讯 `qt.gtimg.cn/q=<codes>`
`encoding='gbk'`、`referer='https://gu.qq.com/'`、`raw=True`、`site='tencent'`、`tier='tier0_api'`。
响应按 `;` 分行、行内 `v_<code>="..."` 取 `'"'` 间内容、按 `~` 切分。已验证字段索引，出处
`finance_deep_collector.py:477-486`：

| 索引 | 含义 |
|---|---|
| `f[1]` | 名称 |
| `f[3]` | 现价 |
| `f[30]` | 时间戳串，含日期与时分秒（**精确位数与分隔符由第 0 步实测确认**，见 §8.1 归一化规则） |
| `f[32]` | 涨跌幅 % |
| `f[37]` | 成交额（元），`/1e8` 得亿 |

既有代码把 `f[30]` 截前 8 位当 `quote_time` 用（`finance_deep_collector.py:486`）。究竟是
`20261116…` 紧凑式还是 `2026-11-16 …` 带分隔符，**不在本设计里靠推理定死**——由 §8.1 的归一化
规则吸收差异，并由第 0 步打印原始字节确认。

### 4.2 新浪 `hq.sinajs.cn/list=<codes>`
`encoding='gbk'`、`referer='https://finance.sina.com.cn/'`、`raw=True`、`site='sina'`、`tier='tier0_api'`。
按 `;` 分行、`hq_str_<key>="..."` 取键、`,` 切分。已验证字段索引，出处
`finance_deep_collector_v25.py:113-132`（现在 shipping 的 `fx_sources` spot `0.8503401361` 即此通道产物）：

| 键型 | 索引 → 含义 |
|---|---|
| 行情（**必须全格式**，不能 `s_` 短格式，否则 `v[30]` 越界） | `v[0]`名 `v[1]`现价 `v[2]`昨收 `v[3]`开 `v[4]`高 `v[5]`低 `v[8]`量 `v[9]`额 `v[30]`日期 |
| `fx_*` | `v[0]`时间 `v[1]`bid `v[2]`ask `v[3]`昨收 `v[9]`名 `v[10]`日涨跌 |

两站都是单页、单次 GET、批量多标的、无 cookie、无登录态。腾讯 ifzq 与新浪在本轮日更中
`success_rate 1.0`（60 次调用 60 成），是当前最健康的两台主机。

## 5. 明确放弃项（如实登记，不用绕过补齐）

`push2.eastmoney.com/api/qt/clist/get`（盘中板块/个股截面）、
`.../api/qt/stock/fflow/kline/get`（分钟级主力净流入）、`.../api/qt/kamt.rtmin/get`（北向分时）
三项**不采集**。理由：push2 族对本机为按主机配额的主机级限速（v2.6 实测握手后 RemoteDisconnected，
非 401/403、非挑战页，冷却 75 秒仍失败；v2.7 首探仍在，登记于 `finance_deep_collector_v27.py:79`），
且有验证器盯每轮次数。盘中分钟轮询等于按分钟撞一个正在限速我们的主机，违宪。

**结论登记**：本旁路没有盘中资金流。`flow_history` 仍只有 v2.5 通道的存量，其窗口
（`flow_history.window.end`）即该证据的新鲜度上界，任何引用必须带这个日期。

## 6. 执行体与调度

- 新增 `examples/collector_intraday_v28.py`，一个**自持到收盘的循环进程**，纯 python，不经模型。
- Qoder cron 每交易日 **09:25** 一条（`25 9 * * 1-5`，Asia/Shanghai，cwd 同日更任务），提示词只允许
  执行一次 `PYTHONIOENCODING=utf-8 python collector_intraday_v28.py`，不描述任何采集逻辑、不要求重试。
  每天 1 次模型会话，帧由进程自己发。选此形态而非 `*/5` cron 的理由：后者等于每天起 78 个 agent 会话
  去执行一条 shell，成本与噪声不成比例。
- 进程状态存于 `data/intraday_ledger.json`（不用内存）：重启后按 `last_tick_ts` 判 cadence，
  不重打已取的帧；断帧记入 `skipped_ticks`，**不回补**（历史分钟数据不可得，回补即编造）。
- 退出条件（任一命中即退，退出码 0 并写 `stop_reason`）：到 A 窗尾且 H 窗尾已过／达全场调用上限／
  达进程存活上限 7h／同站连续 3 次熔断／`--once` 单帧模式完成。
- 幂等：同一 `YYYYMMDD` 内 `seq` 单调，重复启动只追加新 seq，不改写旧行。

## 7. 节流与预算（阈值先于结果写死）

| 项 | 灰度期（第 1 步） | 满速（第 2 步） |
|---|---|---|
| tick 周期 | 60 min | 5 min（±15s 抖动，避免均匀节拍被识别为机器） |
| 每 tick 调用 | 2（1 腾讯 + 1 新浪），严格串行 | 2 |
| 单站日上限 | ≤ 8 | ≤ 80 |
| 全场日上限 | ≤ 16 | ≤ 160 |
| 进程存活上限 | 7 h | 7 h |
| 站间隔 | 继承 `fetch()` 全局 `REQUEST_INTERVAL = 0.35s`（`finance_deep_collector.py:36`） | 同 |
| 修复预算 | 继承 `REPAIR_BUDGET_PER_SITE = 3`（`finance_deep_collector.py:91`） | 同 |
| 熔断 | 同站连续 3 次 `transport`/`bot_wall` → 当日整站停摆 + 写 `stop_reason`；下一个自然日才是下一次合法尝试 | 同 |
| 退役 | 任一主机连续 2 个交易日熔断 → 该站下线，只留另一站，并在 ledger 记 `retired_sites` 列表（跨日机制见 §7.1） | 同 |

### 7.1 退役与熔断的跨日语义（终审 I-1 修复，用户 2026-11-17 确认）

生产执行体是每天 09:25 新起的进程，台账按日重建——所以下面四条是"连续 2 个交易日熔断"
这句话的机械定义，缺一条该机制就只在字面上存在：

1. **连续性判据**：`fuse_days_by_site` 记连续熔断日数。换日重建（`roll_ledger`）时，仅当
   `fuse_last_date_by_site[site]` 等于台账旧 date（上一被尝试日就是熔断日）才结转，否则清零——
   中间穿插过被尝试且未熔断的日子，链就断。
2. **空档日不断链**：周末／机器关机不产生台账写入，没有"干净的尝试日"穿插，链保持。通道无法
   区分休市与停摆，保守方向是下线——与 §15.5 `skipped_ticks` 不回补同口径（用户确认项）。
3. **退役＝永久下线**：`retired_sites` 跨日保留，仅人工修改台账可复活；退役站不发起任何调用
   （是"不呼叫"，不是"呼叫了不计"）。
4. **全下线终态**：两站都在 `retired_sites` 时 `apply_retirement` 写 `stop_reason='all_sites_dead'`；
   且 `tick_plan` 直接从 `retired_sites` 派生拦截（不依赖 `stop_reason` 跨日存活），隔日重启同样拦。

满速是日更（60 次/日）的 2.6 倍请求量，全压在两台当前 100% 成功的主机上——这是本设计唯一真实代价，
也是必须先 60 分钟灰度 3 个交易日的全部理由。

**不采用任何外部限流阈值数字**。京东金融 H5 的 300 RPM 实测结论属另一主机另一业务，不可迁移到
腾讯/新浪行情接口。

## 8. 交易日与收盘判据：用载荷自证，不猜日历

仓库内不存在交易日历文件（`data/` 已查）。判据来自响应自身。

### 8.1 日期归一化（先定这条，否则 §4 的字段位数分歧会变成新的口径缺陷）
```python
def stamp8(raw):            # 两站共用
    digs = re.sub(r'\D', '', raw or '')
    return digs[:8] if len(digs) >= 8 else None      # 'YYYYMMDD'；拿不到就是 None
```
- 腾讯用 `f[30]`，新浪用 `v[30]`，两站各自归一后比较，**不假设分隔符与位数**
- `stamp8` 返回 None → 该帧 `status=stamp_unparsable`，计入 `skipped_ticks`，并打印原始字节
  （宁可丢一帧并留证据，也不要"看起来像日期"就采信）
- 与今天比较一律用 `dt.date.today().strftime('%Y%m%d')`，不用字符串前缀匹配

判据：
1. `today.weekday() >= 5` → 不发请求，写 `non_trading: weekend`，退出 0
2. 发**第一帧**：两站 `stamp8` 任一 == 今天 → 今天是交易日，进入循环
3. 二者都是旧日期 → 写 `non_trading_or_holiday` + 附带两个归一化值，退出 0。
   **全天只花 2 次调用**即可确认节假日
4. 循环中每帧再比一次：若某帧 `stamp8` 跳回昨天，说明已进入下一个日历日而市场未开 → 停
5. 窗尾：A 窗尾 15:00 后打最后一帧标 `session_close_a`；H 窗尾 16:00 后标 `session_close_h`。
   港股半日市不硬编码——由归一化报时与累计成交额自然暴露，观察期内如实登记

两站归一化结果不一致时以**较早者**为准（宁可少一帧，不可虚标一天），并把不一致本身记进
`stamp_disagreement` 计数——这个计数若在第 1 步灰度期非零，说明我对某一站 `f[30]`/`v[30]`
的理解仍是错的，**不得直接升第 2 步**。

### 8.2 每帧记录的报时
`quote_stamp` 存归一化后的 8 位日期；原始串另外存一份 `quote_raw`，供 §8.1 的解析失败复查用。

## 9. 产物与写入协议

```
data/intraday/YYYYMMDD.jsonl      一 tick 一行，append-only
data/intraday_ledger.json         当日累计 + 停摆原因
```

每行 schema：
```
{ts_local, session_date, src_checked, seq, fx_hkd_cny,
 symbols: {code: {name, last, pct, amount_yi, open, high, low, volume,
                  quote_stamp, quote_raw}},
 calls, ok, failures: [{site, failure}], status, stamp_disagreement,
 band_anchors: {...}, unfilled_codes: [..]}
```
`status ∈ {ok, degraded, stamp_unparsable, non_trading_holiday, session_close_a, session_close_h}`

ledger schema：
```
{as_of, date, ticks, skipped_ticks, calls_by_site, ok_by_site, consecutive_fuse_by_site,
 fuse_days_by_site, fuse_last_date_by_site, retired_sites,
 last_tick_ts, session_date, cadence_s, stop_reason, non_trading}
```

- 原子写：先写 `.tmp` 再 `os.replace`；`.jsonl` 用追加句柄 + 每行 `flush`
- **不复用 `save_ledger()`**——它写死 `LEDGER_PATH = data/ann_density_ledger.json`
  （`finance_deep_collector_v27.py:36,155`）
- `API_LOG` 是 `finance_deep_collector.py:37` 的**进程内列表**，旁路进程的调用天然不会流进
  `call_ledger_v27`；这一点由 §10 判据 3 主动验证，不靠"应该没问题"

### 9.1 标的集：从既有表派生，不新写代码表

`finance_deep_collector_v27.py:52-66` 已有一张 `SERIES = [(序列名, 腾讯 symbol, 新浪 symbol|None)]`
共 24 条，是日更年线正在用的映射，含 `hkHSI`/`hkHSTECH` 这类**只有该表才给得出**的形式。
旁路**必须 import 这张表**，不得自带一份标的清单——自带清单就是再造一把与产物不同源的尺子。

| 来源 | 数量 | 规则 |
|---|---|---|
| `SERIES` 腾讯列 | 24（全有值） | 逐字用 `tx_sym`，一次 GET 全部带上 |
| `SERIES` 新浪列 | **14**（`sina_sym is not None`） | 其余 10 条港股按 `series_without` 的既有结论**不走新浪日线源** |
| 新浪港股指数 | 0（证据表留名 2） | `b_rt_hsi`、`b_rt_hkHSTECH`，出处 `finance_api_probe.py:56`。**前置修正 H：probe 产物实测空串（200/53B/`hq_str_b_rt_hsi="";`）→ 不进新浪请求表**，只在 collector 的 `SINA_HK_EMPTY_FORM` 单列带注释的证据表留名留证据，不与 `SERIES` 混写，等实测有形式再换 |
| ETF（`allocations_v27` 带数字代码的） | 5 | `沪深300ETF(510300)`、`半导体ETF(512480)`、`恒生互联网ETF(513330)`、`科创50ETF(588000)`、`创业板ETF(159915)`；代码从 `allocations_v27` 的括号内现取，前缀按 `SERIES` 既有规则（`5x/6x→sh`、`0xx/1xx/3xx→sz`） |
| 可转债ETF/指数化工具(中证转债) | 0 | **`allocations_v27` 里这个条目没有数字代码 → 登记为不采，不去猜代码** |
| FX | 1 | 新浪 `fx_shkdcny` |

预期计数：腾讯 29 支、新浪 19 支 + FX（新浪合计 20；前置修正 H 后 `b_rt_*` 两条不请求，
14 SERIES + 5 ETF = 19，加 FX 共 20）。前缀规则对 ETF **未被本仓库证据覆盖**，所以它由实测兜底：
第 0 步必须打印 `unfilled_codes`（返回空或 `last<=0` 的代码），非空则**改掉规则而不是放过帧**。

判据 9 的阈值改为由此派生：`len(symbols) == 29`（腾讯侧全量），且新浪侧命中数 == 19
（运行时由 `SERIES`/`allocations_v27` 派生，不写死常量），
任何一支 `last<=0` 落进 `unfilled_codes` 并使该帧 `status=degraded`。

## 10. 隔离验证器

新增 `examples/test_intraday_isolation_v28.py`，沿用现有验证器风格（socket 换成会抛错的垫片、
写只进 tempfile、退出码非零即不过）。判据名与阈值先写死，再看结果。

| # | 判据 | 通过条件 |
|---|---|---|
| 1 | `daily_chain_never_reads_intraday` | 在 `analyze_v27.py`、`audit_unavailable_claims_v29.py`、三个 `test_*`、三份 `generate_*v7/v27`、`collector_daily_v27.py` 源码中 grep `intraday`，命中数 == 0 |
| 2 | `daily_artifacts_untouched` | 跑一帧前后，`ah_share_api_deep_data_v27.json`／`ah_share_metrics_v27.json`／`freshness_ledger.json`／`ann_density_ledger.json`／`evolution_journal.json`／三份 v7 PDF 的 (mtime, size, sha1) 全等 |
| 3 | `call_ledger_not_polluted` | 前后 `call_ledger_v27.total_calls` 与 `committed` 不变 |
| 4 | `push2_never_called` | 旁路进程 API_LOG 中 `site` 含 `eastmoney` 的条数 == 0 |
| 5 | `cadence_floor_respected` | 相邻 tick 间隔 ≥ `cadence_s * 0.8` |
| 6 | `per_site_daily_cap` | `calls_by_site[site]` ≤ 当日生效上限（灰度 8／满速 80） |
| 7 | `session_date_self_evidenced` | 每帧 `session_date` == 文件名日期，或该帧 `status ∈ {non_trading_holiday, stamp_unparsable}`；且 `session_date` 必须等于两站 `stamp8` 的较早者 |
| 8 | `no_signal_emitted` | 产物递归键集中不含 `signal/weight/score/adj/ratchet/sigma_target` |
| 9 | `gbk_ok_and_symbols_complete` | 腾讯侧 `len(symbols) == 29`、新浪侧命中 `== 19`（均由 §9.1 派生，不写死常量式表达，实际以运行时 `SERIES` 长度算出），所有 `last > 0`，`unfilled_codes == []` |
| 10 | `fuse_stops_same_day` | 构造两次熔断事件 + 第三次 → 断言当日 `ticks` 不再增长 |
| 11 | `trigger_bands_derived_not_typed` | 扫 `collector_intraday_v28.py` 源码：`BAND_POLICY` 块以外，任何 ≥ 50 的 float 字面量出现在价格比较/打印语句中即 FAIL。即"政策旋钮可以是字面量，带锚必须是派生值"。上一轮的 `42.0/42.88/377.6/550/448.0` 属禁止形态 |
| 12 | `trigger_bands_window_is_closed_session` | 派生函数使用的窗 begin/end 必须逐字等于运行时读到的 `year_price_history.window`（**不得写死 243/247**——11-16 那跑已把窗滚动过，写死根数就是再造一把旧尺子）；`ma250` 是否存在由实测 N 判定并打印 N |

判据 1、2、11、12 是本设计的主体：**"旁路"不是靠我小心不写进去，而是靠 grep 与哈希证明它进不去，
且带锚不会悄悄变成另一轮尺子。**

## 11. 触发位带：从"抄数字"改为"启动时重算"

上一条回复里我提议把 `42.00~42.88`／`377.60`／`550` 当常量打印。**这个做法我自己否掉**：它正是本仓库
反复复发的缺陷族——"尺子钉在另一轮的状态上"（`year_structure_v27.panel` 的 320 根 `year_ret_pct`、
MA250 被全窗均值静默替代都属此类）。17:39 那次日更已经把 11-16 那根收线写进序列，上面三个数字
**现在就已经不是当时的值了**。

改为：进程启动时从一个只读输入现算带锚，每个锚都带派生名，打印时同时给"当前重算值"与"来自哪个字段"。
只读输入 = `data/ah_share_api_deep_data_v27.json` + `data/ah_share_metrics_v27.json`，日更每天刷新它们。
本节各式与本次会话出上一轮触发位所用的临时脚本（`D:/tmp/entry_levels2.py`，**非仓库产物，已删**）
**经终审 OOS-1 登记修正后**同口径；把公式抄进本文档就是为了那份临时脚本消失后尺子还在。

### 11.0 带的通用构造规则（三只都走这一条）
```
anchors = {派生名: 价格}          # 每个锚必须由函数产出，带派生名
Z_lo, Z_hi = min(anchors), max(anchors)
spread = Z_hi / Z_lo - 1
收敛判定: spread <= 0.03 → 打印 [带] Z_lo~Z_hi
          spread >  0.03 → 打印 [锚不收敛] 并列出全部锚值 —— 不合成一个假带
```
`0.03` 属 §11.5 的策略常量，不是价格。上一轮我给的神华H 五锚极差 `42.00~42.88` 为 2.1%，属收敛；
**这不保证今天仍收敛**——17:39 那次日更已写入 11-16 收线，锚已移动。

### 11.1 中国神华H `01088.HK`
| 锚 | 派生式 | 出处字段 |
|---|---|---|
| `ma20` / `ma120` | 序列收盘的近 20／120 根均值；`ma250` 在样本 <250 时打印"不存在（样本 N<250）"，**禁止用全窗均值顶替** | `year_price_history.series['中国神华H(01088.HK)']` |
| `p50` | 窗内收盘线性插值 50 分位 | 同上 |
| `parity_40` | `a_last / (1 + PREMIUM_TIER/100) / FX` | A 收盘 `中国神华(601088)`；`FX = ah_premium['中国神华'].h_in_cny / .h_hkd` |
| `dy_target` | `dv * (1 - HK_TAX) / FX / (DY_AFTER_TAX_TARGET/100)`，其中 `dv = a_last × dy_a / 100` | `valuation_xueqiu['中国神华(SH601088)'].dividend_yield` |
| 估值缺项 | `valuation_xueqiu` 内**无 01088 条目** → 不得用 A 端 EPS 除 H 端 HKD 价得"H 的 PE"；只能报 H-in-CNY 与 EPS 的算术比并明标"算术结果，非采集值" | — |

### 11.2 腾讯控股 `00700.HK`
| 锚 | 派生式 |
|---|---|
| `pe_eps` | `eps = 快照price / 快照pe_ttm`（必须同源同快照），再 `PE∈{12,13,14}` → 三档下沿 |
| 失效位 | `eps * 12`（PE 12），标注为算术结果不是采集值 |
| 阶梯 | L1＝现价~`pe_eps(13)`；L2＝`pe_eps(12)`~`pe_eps(12.5)`；右侧带＝`ma20`~`ma20*(1+σ20*√5)` |
| 资金证据 | `flow_history` 的 00700 条目打印时**必须带其 window.end 日期**，不得当实时值 |

注记（终审 OOS-1/OOS-2 收口）：`eps` 是**展示锚**——只出现在 anchor_note/notes（说明同源同快照口径），
**不进极差集合**；极差集合 = {pe_12, pe_13, pe_14}。eps 混入极差会使 spread 恒为 14/1−1 = 1300%
（结构常量，非锚离散度），且 lo 不再是 §11.0 语义下的带下沿。

### 11.3 中际旭创 `300308`（门控型，不是带）
| 门 | 判据 | 实时性 |
|---|---|---|
| G1 σ 收敛 | `σ20/σyear ≤ vol_regime.sigma_20d_over_year_sigma`（市场态，当前 1.247） | 日更刷新 |
| G2 站上成本 | 收盘 ≥ `prime_cost_key_a['中际旭创(300308)'].cost_20d` | 日更刷新 |
| G3 板块资金 | `flow_history` 通信设备 `last5 ≥ 50亿` | **陈旧**：打印必须附 `flow_history.window.end` 与"非实时"字样 |
| 失效位 | `invalid = min(v[-60:])`（窗内 60 日低，纯派生，无第二候选）。上一轮口头报的 `448.00` 即该式的旧值 | 日更刷新 |

### 11.4 呈现规则
- 带锚只写 stdout，外加 `.jsonl` 每行一个**独立子对象** `band_anchors`，内部只允许
  `price / lo / hi / anchors{派生名:值} / spread / converged` 五类键。§10 判据 8 的黑名单
  （`signal/weight/score/adj/ratchet/sigma_target`）对 `band_anchors` **不豁免**——它本来就只装价格坐标。
  这个"不豁免"必须显式写进验证器，不能默认放行。
- 命中打印用格式模板，**模板里不许出现任何具体数字**：
  `[带内] {code} 现价 {price:.2f} ∈ {lo:.2f}~{hi:.2f}（{派生名}={值} …，极差 {spread:.1%}）`
  未收敛则打印 `[锚不收敛] {code} 极差 {spread:.1%} > 3%，五锚：…`——不合成假带
- **不打印任何"该买/该卖/目标价"**。带锚是坐标，不是指令；预测与仓位仍由日更链路的规则层负责

### 11.5 策略常量（集中一处，逐个注释来源）
```python
BAND_POLICY = {
    'CONVERGE_MAX_SPREAD': 0.03,      # 本设计 §11.0，人为选定，非采集值
    'PREMIUM_TIER':        40.0,      # A/H 溢价档，单位 %；当前实际溢价另从 ah_premium 读并同屏打印
    'HK_TAX':              0.20,      # 港股通个人红利税；政策值，不在数据里
    'DY_AFTER_TAX_TARGET': 4.5,       # 税后息率目标，单位 %；人为选定
    'PE_TIER':             [12, 13, 14],  # 腾讯估值档，人为选定
    'FLOW_GATE_YI':        50.0,      # 旭创板块资金门，单位亿；人为选定且非实时
}
```
区分清楚：**这些是政策旋钮（可以是字面量），带锚是价格（必须派生）**。§10 判据 11 扫的是后者。
四个"人为选定"的旋钮若改动，属参数变更，不属数据变更，不需要重新过闸门。

## 12. 错误处理映射（全部继承 `fetch()` 的既有分类，不新增绕过）

| `fetch` 返回的 failure | 旁路处置 |
|---|---|
| `ok` | 正常落帧 |
| `no_data` / `parse` | 该帧 `status=degraded`，计入 `skipped_ticks`，不消耗预算（`soft=True`） |
| `transport` | 计 1 次连续熔断；不重试（`retries=0`） |
| `bot_wall`（401/403/429/挑战页） | **授权信号**：不修复、同轮不重试、不改请求头、不换 IP/host、不用任何凭证；计熔断 |
| `compliance_block` | 硬停：整进程退出，`stop_reason=compliance_block`，登记不补齐 |
| `not_found` | 该方向停止，不占预算、不排到明天 |

## 13. 升档与退役

- **第 0 步**（批准后即可做，不注册 cron）：`python collector_intraday_v28.py --once` 跑 1 帧，
  并额外打印两站 `f[30]`/`v[30]` 的**原始字节**供我与你同屏核对 §8.1 归一化是否成立。今天已收盘，
  会取到 11-16 收线帧，正好当解析基线 + 打印三个带锚的重算值（并与上一轮的
  `42.00~42.88`／`377.60`／`550` 对照，差异如实列出，不解释成"优化"）。
  第 0 步还负责确认 `valuation_xueqiu` 里 01088 是否仍无条目、`ah_premium` 键名是否仍是"中国神华"。
- **第 1 步**：3 个交易日 ×60 分钟。升档前置＝§10 十二条判据全绿 **且** 两站
  `ok_by_site/calls_by_site` 均 == 1.0 **且** 零熔断 **且** `stamp_disagreement` 累计 == 0
  （最后一条是 §8.1 的自检：非零说明我对报时字段的理解仍然错，不许带病升速）。
- **第 2 步**：降 5 分钟、扩 H 窗到 16:00。
- **退役条件**：任一主机连续 2 个交易日熔断 → 该站下线；两站都退役 → 旁路整体下线并保留 ledger
  作为不可得证据。连续性与跨日结转按 §7.1 的机械定义判（终审 I-1 前该机制不可达，修复后以
  `retired_sites` 派生拦截，隔日重启仍拦）。旁路属可选功能，出问题直接关，不影响日更链路一个字。

## 14. 交付物

| 文件 | 动作 |
|---|---|
| `examples/collector_intraday_v28.py` | 新增 |
| `examples/test_intraday_isolation_v28.py` | 新增 |
| `data/intraday/`（目录）＋ `data/intraday_ledger.json` | 运行时产物 |
| Qoder cron 任务（每天 09:25） | 第 1 步开始时才注册 |
| 现有文件 | **修改数 0** |

## 15. 风险与不确定性（如实登记）

1. **把健康主机打成限速对象**是首要风险。缓解：上限写死、连续 3 次即整日停、灰度 3 日。
2. H 股序列在本数据集仍是单源（`year_structure_v27.second_source.series_without` 明列 10 条，含
   01088 与 00700，原因"新浪 json_v2 实测不提供 HK 日线"）。旁路会新增腾讯实时源，但**日频双源互验
   仍不成立**，不能因此宣称 H 股已双源。
3. 盘中成交额是**当日累计**口径，不是区间增量。要得到分钟增量须自差分，本设计不做（会引入新的
   口径错误面），只打印累计并如此标注。
4. 触发位带随日更每天移动。这是**特性不是缺陷**——但意味着我上一轮报给你的 `42.00~42.88` 等数字
   在 11-16 收盘后已过期，本设计生效后以每次启动的重算值为准。
5. 09:25 cron 依赖机器当时在可执行状态。今天 15:30 的任务实际 17:37 才起跑，已证明这个前提不可靠；
   旁路会同样漏帧，`skipped_ticks` 如实反映，不回补。

## 16. 决定记录与未决项

已定（用户 2026-11-16 确认）：执行体＝每天 09:25 一条 Qoder cron 拉常驻纯 python 进程；
灰度＝60 分钟 ×3 个交易日再降 5 分钟；盯触发位＝要，且只写 stdout 与 `band_anchors` 坐标、不出指令。

本设计内自行收紧的三处（均为改掉我自己上一轮的隐患，不是新增范围）：
1. 带锚从"抄数字"改为"启动时从日更产物重算"——上一轮的 `42.00~42.88/377.60/550/448.00`
   已随 11-16 收线过期，抄进代码就是一把钉在旧轮次上的尺子
2. 日期字段不靠推理定位数，改为 `stamp8` 归一化 + 原始字节留存 + `stamp_disagreement` 自检
3. 标的集从 `SERIES`/`allocations_v27` 派生，没有数字代码的 `可转债ETF(中证转债)` 登记为不采

**未决项：无。** §7 的预算、§8 的判据、§10 的十二条、§11 的锚式、§13 的升档前置都已定死，
实施阶段不需要再做设计判断。若实施中发现某条判据无法成立（例如 ETF 前缀规则错），
处置是**按 §9.1 改规则并如实登记**，不是放宽判据。

