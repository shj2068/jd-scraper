# ACRA v4.3 自我进化报告

- 日期：2026-12-20；前代：ACRA v4.2；类型：纯本地证据驱动（零新增外部请求）
- 证据面：11 个文件 13 帧 / 10 个有帧交易日（7 天 ok 帧 + 3 天收线帧）+ 1 非交易日自检帧；两站各 calls=13 / ok=13（ok/calls=1.0）；零熔断（0 帧有 failures）；stamp_disagreement 全 0；unfilled_codes 非空帧=0；每帧 [29] 标的；cadence=[3600]
- confidence 复评：decision 0.9→0.92；behavior 0.85→0.88
- 口径更正：Ruling 48「calls=15」系逐帧累加重复计入当日累计值；按每日末帧口径两站各 13 次，ok/calls=1.0 不变、§13 前置结论不变

## 新增决策条目（Decision Expert v4.3）
### ramp_to_full_promotion — 灰度→满速升档：§13 四前置在 10 个有帧交易日/13 帧上全绿，用户批准后只改同一条 cron 的命令行加 --tier-full；full 档参数与 H 窗 16:00 早已写死在代码并被判据钉住（代码零修改）
- 升档前置四条（§10 十二条全绿、两站 ok/calls=1.0、零熔断、stamp_disagreement 累计 0）　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ '升档前置'）
- 第 2 步定义：降 5 分钟、扩 H 窗到 16:00　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ '**第 2 步**：降 5 分钟、扩 H 窗到 16:00'）
- 满速档参数写死在 CAPS['full']（300s/±15s/每站 80/全场 160/80 帧）　（证据：examples/collector_intraday_v28.py ∋ "'full': {'cadence_s': 300, 'jitter_s': 15, 'per_site': 80, 'total': 160,"）
- H 窗尾 16:00 以常量写死（SESSION_TAIL_H）　（证据：examples/collector_intraday_v28.py ∋ "SESSION_TAIL_A, SESSION_TAIL_H = '15:00', '16:00'"）
- --tier-full 是进入满速档的唯一开关　（证据：examples/collector_intraday_v28.py ∋ "tier = 'full' if '--tier-full' in argv else 'ramp'"）
- 满速参数已被判据 caps_are_the_spec_numbers 钉死　（证据：examples/test_intraday_isolation_v28.py ∋ 'caps_are_the_spec_numbers'）
- 升档执行：同一条 cron 只改命令行加 --tier-full（revision 2）　（证据：../.superpowers/sdd/2026-11-16-intraday-sidechannel/progress.md ∋ '--tier-full'）
- 升档复评与执行留痕（Ruling 48，2026-12-20）　（证据：../.superpowers/sdd/2026-11-16-intraday-sidechannel/progress.md ∋ 'Ruling 48'）
### gray_budget_utilization — 灰度期实测预算利用率：每日 1–2 帧，远低于灰度上限 8/站/日；两站全期各 13 次调用全部成功（帧 calls/ok 为当日累计，口径取每日末帧）
- 每站当日上限固定表述（灰度 8／满速 80）　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'per_site_daily_cap'）
- 采集器 retries=0，失败只计熔断不重试　（证据：examples/collector_intraday_v28.py ∋ 'retries=0'）
- 断帧按槽位计数（missing_frames）　（证据：examples/collector_intraday_v28.py ∋ 'def missing_frames'）
### execution_body_dependency — 本地执行体可用性是帧稀疏的主导变量：13 帧零失败而每日仅 1–2 帧、12 个工作日无帧 → 漏帧来自执行体离线/休眠而非通道；0 帧日不计不回补
- spec §15.5 预先登记同一风险：09:25 cron 依赖机器可执行状态，旁路会同样漏帧　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ '09:25 cron 依赖机器当时在可执行状态'）
- 漏帧不回补（历史分钟数据不可得，回补即编造）　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ '不回补'）
- 断帧只登记不回补　（证据：examples/collector_intraday_v28.py ∋ '缺口只登记不回补'）
- 进程存活上限 7 小时（process_cap）兜底卡死进程　（证据：examples/collector_intraday_v28.py ∋ 'PROCESS_CAP_S = 7 * 3600'）
- 本地 cron 只在 App/运行体在线时执行（整周离线=全槽停摆，Ruling 47）　（证据：../.superpowers/sdd/2026-11-16-intraday-sidechannel/progress.md ∋ '本地 cron 只在 App/运行体在线时执行'）
- 一次性复评任务因离线过期未触发，复评于 2026-12-20 补做　（证据：../.superpowers/sdd/2026-11-16-intraday-sidechannel/progress.md ∋ '60ec2b87'）

## 新增行为条目（Behavior Expert v4.3）
### cadence_transition — 灰度 60 分钟（jitter 0）在全部 13 帧生效；满速档 5 分钟 ± 15s 抖动（±5%），run_loop 每轮按 cadence±jitter sleep
- 节奏下限判据：相邻 tick 间隔 ≥ cadence_s*0.8　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'cadence_floor_respected'）
- run_loop 每轮 sleep 为 cadence±jitter　（证据：examples/collector_intraday_v28.py ∋ "caps['cadence_s'] + random.uniform(-caps['jitter_s'], caps['jitter_s'])"）
- cadence_s 随档位写入台账　（证据：examples/collector_intraday_v28.py ∋ "led['cadence_s'] = caps['cadence_s']"）
- 满速档 cadence=300s / jitter=15s 写死　（证据：examples/collector_intraday_v28.py ∋ "'full': {'cadence_s': 300, 'jitter_s': 15, 'per_site': 80, 'total': 160,"）
- 满速档参数被 caps_are_the_spec_numbers 钉死　（证据：examples/test_intraday_isolation_v28.py ∋ 'caps_are_the_spec_numbers'）
### gray_frame_shape — 灰度实际出帧形：11 个文件 13 帧（1 个非交易日自检帧 + 10 个有帧交易日 12 帧）；多数交易日 1 帧、最高 2 帧；每帧 29 标的、unfilled_codes 全空、stamp_disagreement 全 0
- 实测帧记录 cadence_s=3600（灰度档）　（证据：data/intraday/20261217.jsonl ∋ '"cadence_s": 3600'）
- 实测末帧 unfilled_codes 为空　（证据：data/intraday/20261217.jsonl ∋ '"unfilled_codes": []'）
- 实测末帧 failures 为空（全期 13 帧同为空，见 observed）　（证据：data/intraday/20261217.jsonl ∋ '"failures": []'）
- status 集合含 non_trading_holiday 与 session_close_h　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ 'non_trading_holiday'）
- 帧以 append-only 追加落盘　（证据：examples/collector_intraday_v28.py ∋ 'def append_frame'）
### execution_body_cadence_dominance — 帧稀疏（每日 1–2 帧、12 个工作日无帧）与零失败并存 → 节奏损失由本地执行体离线/休眠支配，而非通道失败；满速档（80 帧/日）会把这一风险放大得更明显
- spec 预先登记：09:25 cron 依赖机器可执行状态，旁路会同样漏帧　（证据：docs/superpowers/specs/2026-11-16-intraday-sidechannel-design.md ∋ '09:25 cron 依赖机器当时在可执行状态'）
- 本地 cron 只在 App/运行体在线时执行　（证据：../.superpowers/sdd/2026-11-16-intraday-sidechannel/progress.md ∋ '本地 cron 只在 App/运行体在线时执行'）
- 漏帧只登记不回补　（证据：examples/collector_intraday_v28.py ∋ '缺口只登记不回补'）
- 复评任务离线过期（Ruling 47/48 留痕）　（证据：../.superpowers/sdd/2026-11-16-intraday-sidechannel/progress.md ∋ '60ec2b87'）

## 局限与下一步
- 满速档（--tier-full，cadence 300s ±15s）尚无任何实战帧；cron 8b534b93 revision 2 下次触发 2026-12-21 09:25 CST 才首次运行
- 灰度实测帧稀疏（每日 1–2 帧、10 个有帧交易日仅 12 帧、12 个工作日无帧）：根因为本地执行体离线/休眠，非链路缺陷；满速档同样受该风险支配
- 无真实熔断/退役样本：fuse/retire 语义仍只由离线判据与验证器证明，未被实战触发
- confidence 仅小幅上调（decision 0.9→0.92、behavior 0.85→0.88）；待满速档积累多日帧后再评
