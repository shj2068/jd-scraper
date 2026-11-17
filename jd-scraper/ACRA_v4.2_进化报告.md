# ACRA v4.2 自我进化报告

- 日期：2026-11-17；前代：ACRA v4.1；类型：纯本地证据驱动（零新增外部请求）
- 判据钉死数：103；终审变异对照行数：12；I-1 新判据 grep 命中：6 条
- 首日旁路台账：ticks=1, calls_by_site={'tencent': 1, 'sina': 1}, ok_by_site={'tencent': 1, 'sina': 1}, stamp_disagreement=0

## 新增决策条目（Decision Expert v4.2）
### channel_tiering — 采集通道分级：主链路（九段日更）与旁路（盘中快照）物理隔离，隔离靠 grep+哈希证明而非操作自觉
- 主链路任何脚本不得读旁路产物，判据用 grep intraday 命中数==0 证明　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'daily_chain_never_reads_intraday'）
- 日更产物 (mtime,size,sha1) 全等是旁路运行的前置核对　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'daily_artifacts_untouched'）
- 旁路产物键面禁止出现决策词（signal/weight/score/adj/ratchet/sigma_target）　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'no_signal_emitted'）
### budget_governance — 预算写死、单帧一次、retries=0；灰度上限 8/站/日，满速 80/站/日
- 每站当日上限判据固定表述（灰度 8／满速 80）　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'per_site_daily_cap'）
- 采集器重试次数为 0，预算记账走 try/finally　（证据：examples/collector_intraday_v28.py ∋ 'retries=0'）
### fuse_and_retirement — 连续 3 次失败当日熔断；熔断日相邻累计 2 日退役该站；两站全退役→旁路整体下线（all_sites_dead）；空档日不断链（用户 2026-11-17 确认）
- 跨日结转由 roll_ledger 按 fuse_last_date_by_site 相邻性决定　（证据：examples/collector_intraday_v28.py ∋ 'def roll_ledger'）
- 双退役终态由 apply_retirement 派生写入　（证据：examples/collector_intraday_v28.py ∋ "'all_sites_dead'"）
- 次日重启仍拦（派生拦截不依赖 stop_reason 存活）　（证据：examples/test_intraday_isolation_v28.py ∋ 'both_retired_stay_blocked_after_reload'）
- 熔断事件按日登记，结转判相邻　（证据：examples/test_intraday_isolation_v28.py ∋ 'fuse_event_dates_the_streak_for_the_rollover'）
- 空档日不断链+陈旧清零的结转判据　（证据：examples/test_intraday_isolation_v28.py ∋ 'roll_keeps_adjacent_streak_and_zeroes_stale'）
- 退役站永不调用（含 API_LOG 污染注入下的核对）　（证据：examples/test_intraday_isolation_v28.py ∋ 'retired_site_is_never_called'）
- 跨日语义条款本体　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ '7.1'）
### authorization_signals — bot_wall（401/403/429/挑战页）与 compliance_block 归类为授权信号：记录即停，不修复、不重试、不改头、不换 IP
- 旁路宪法段对 bot_wall 的授权信号定性　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'bot_wall'）
### judgment_discrimination — 每新增一条判据必须做一次变异对照：只有目标判据变红才算有效；全绿不等于有效
- 终审两轮修复派发的逐条变异红/绿对照均记录在案　（证据：../.superpowers/sdd/2026-11-16-intraday-sidechannel/final-review.md ∋ '验证与变异自检'）
- 判据总数为钉死值，计数不符即 FAIL　（证据：examples/test_intraday_isolation_v28.py ∋ 'verifier_judgement_count_pinned'）

## 新增行为条目（Behavior Expert v4.2）
### cadence_ramp — 先 60 分钟×3 个交易日灰度，判据全绿且两站健康才降 5 分钟；stamp_disagreement 非零是升档硬门
- 升档前置条款（第 1 步→第 2 步）　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ '升档前置'）
- 节奏下限判据（间隔≥cadence_s*0.8）　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'cadence_floor_respected'）
- stamp 分歧计数是升档硬门　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'stamp_disagreement'）
### cross_day_continuity — 行为状态（熔断/退役）跨日经台账结转继续生效；生产形态是每日新进程，不是常驻
- 单站退役次日续跑判据　（证据：examples/test_intraday_isolation_v28.py ∋ 'single_retired_site_continues_next_day'）
- 第二站退役写终态判据　（证据：examples/test_intraday_isolation_v28.py ∋ 'second_retirement_writes_all_sites_dead_terminal'）
### uniform_interval_corroboration — v3.3 结论（均匀间隔优于随机）在旁路上得到一致性佐证：固定 cadence 调度、无随机抖动，首日 skipped=0
- 节奏字段在台账中固定记录　（证据：data/intraday_ledger.json ∋ 'cadence_s'）
### observation_indicators — 旁路新增三个可观测指标，作为后续轮次的行为证据面
- 带锚派生判据　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'trigger_bands_derived_not_typed'）
- 空值代码必须在第 0 步打印并修规则　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'unfilled_codes'）

## 局限与下一步
- 运行证据仅 1 个交易日 1 帧（20261117，盘前自检帧），升档语义的实战检验从 2026-11-18 cron 首触发开始
- 灰度 3 日判据全绿后应复评 confidence 并考虑吸收真实多日熔断/退役样本（若发生）
