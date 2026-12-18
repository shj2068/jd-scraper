# wonsor-mas — 湾测激光焊接熔深在线监测多子智能体系统（V3.0 参考实现）

基于上传的《湾测多子智能体系统_总体技术架构设计说明书_20261217》（V3.0）、《湾测_激光焊接熔深在线监测系统》产品手册、GB/Z 195—2026《人工智能 工业智能体参考架构》及三份配套 xlsx 资产，落地的一套**可运行、可测试、可审计**的多子智能体系统参考实现。

- 架构口径：**一个编排器 + 八个子智能体 + 五类共享记忆**，六层视图，双总线，七道门控，权限 L0–L4，三条红线。
- 代码性质：纯 Python 标准库 + NumPy，无网络依赖、无真实 PLC；产线侧由 `PlantController` 替身承载，全部流程可在集成测试与演示脚本中复现。
- 合规声明：GB/Z 195—2026 为**指导性技术文件**，本仓库中的自查工具仅作自评参考，**不作符合性判定**。

## 快速开始

```bash
cd D:/tongyi/wonsor-mas

# 1) 全量集成测试（119 个用例，约 3 秒）
PYTHONIOENCODING=utf-8 /d/py3.11/python -m pytest -q

# 2) 端到端演示（五类事件 / 三条红线 / 合规资产）
PYTHONIOENCODING=utf-8 /d/py3.11/python scripts/run_demo.py

# 3) 从上传的 xlsx 重新生成 data/*.json（可选）
PYTHONIOENCODING=utf-8 /d/py3.11/python scripts/import_source_data.py "D:/九通产品/新建文件夹"
```

测试详细输出见 `reports/integration_test_report.txt`。

## 目录结构

```
wonsor-mas/
├── src/wonsor_mas/
│   ├── core/            # 时钟、标识、统一异常、预算账本（表 4-4）
│   ├── contracts/       # 契约信封 Message + 10 类契约注册表与版本兼容规则
│   ├── governance/      # 权限矩阵 L0–L4、授权令牌与双签、红线、G1–G7 门控、结论四要素
│   ├── memory/          # 五类共享记忆：焊缝档案/试验库/失效模式库/工艺卡/模型仓库
│   ├── models/          # 物理公式 J/E、判定模型、代理模型 GP、确定性 LLM 替身
│   ├── bus/             # 事件总线、应用总线、审计哈希链、时统与心跳
│   ├── tools/           # 工具目录（白名单/超时/预算/审计）+ 六个工具实现
│   ├── agents/          # SA-01 ~ SA-08 八个子智能体
│   ├── orchestrator/    # 编排器（确定性 DAG 路由、预算中止、冲突仲裁、降级）
│   ├── runtime/         # 运行时世界装配、产线替身、观测工厂、引导数据、MASSystem 门面
│   └── compliance/      # P0 数据接入清单、RFI 裁定记录、GB/Z 195 自查打分
├── tests/               # 11 个测试文件，119 个集成/单元用例
├── scripts/             # import_source_data.py（数据导入）、run_demo.py（端到端演示）
├── data/                # 由上传 xlsx/pdf 抽取的结构化数据资产
├── docs/                # 解析纪要、架构说明书、落地设计、契约规范、测试报告、合规说明
└── reports/             # 集成测试详细报告
```

## 架构一页纸

```
交互对象/人工关口   工艺工程师 · 当班确认 · 质量 · 管理层
        │
编排层               Orchestrator（代码非模型：固定 DAG 路由 / 预算闸门 / 冲突仲裁 / 失败即降级）
        │
子智能体层           SA-01 感知  SA-02 判定  SA-03 归因  SA-04 调参
                     SA-05 标定  SA-06 报告  SA-07 守门  SA-08 治理
        │
共享记忆层           焊缝档案 · 试验库 · 失效模式库 · 工艺卡 · 模型与策略仓库（单一写者、只追加）
        │
通信与工具层         事件总线（至少一次/幂等/离线缓冲）· 应用总线（串行写/回读/500ms 超时）
                     工具目录（6 个工具，白名单/超时/预算计入/审计）· 心跳（3 次缺失判失联）
        │
安全与治理层         权限 L0–L4 · 七道门控 G1–G7 · 三条红线 · 审计哈希链 · 授权双签
```

五类事件的固定路径（无回边、≤6 跳）：

| 事件 | 任务 | 路径 | 出口 |
|------|------|------|------|
| `weld.result` | 单缝判定与自适应 | SA-01 → SA-02 →（异常时）SA-03 → SA-04 → SA-07 | `param.applied` 或“不建议调整” |
| `judgement.ng` | 异常闭环 | SA-03 → SA-06 →（人确认）→ SA-05 | 8D 初稿＋抽检加严任务 |
| `drift.alert` | 模型复核 | SA-08 → SA-03 → SA-06 | 阈值调整建议或退回重标定 |
| `calibration.done` | 样本入库与复评 | SA-05 → SA-08 → SA-02 | 新版本进灰度或维持现役 |
| `knowledge.query` | 知识问答 | SA-06（必要时 SA-03 供证据） | 带出处回答，无出处即“不确定” |

## 测试覆盖（119 passed）

| 测试文件 | 用例 | 覆盖重点 |
|----------|------|----------|
| `tests/test_contracts.py` | 9 | 10 类契约字段/版本、信封、兼容规则（只增不破） |
| `tests/test_single_writer.py` | 10 | 五类共享记忆单一写者、只追加、纠错追加、模型保留 5 版 |
| `tests/test_orchestration_replay.py` | 8 | 五类事件路由、DAG 无回边 ≤6 跳、批量优先级、幂等重放 |
| `tests/test_audit_traceability.py` | 4 | 审计哈希链完整性、结论四要素、trace 贯穿 |
| `tests/test_fault_injection.py` | 13 | 停 SA-02/03/04/06、工具超时、总线离线、心跳失联等降级 |
| `tests/test_budget_degradation.py` | 8 | 表 4-4 预算超限中止、降级标注可观测 |
| `tests/test_gates.py` | 22 | G1–G7 逐道放行/拒绝/截断/排队/超时跳过与组合 |
| `tests/test_redlines_and_arbitration.py` | 13 | 红线一/二/三、看门狗冻结、人工复位、冲突仲裁 |
| `tests/test_end_to_end.py` | 9 | OK/NG、L1 排队、L2 自动写+回读、8D、抽检、知识问答、漂移、标定灰度、批量 |
| `tests/test_compliance_assets.py` | 10 | P0 清单 35 项/出口 8 项、RFI 24 项/D0 闸门、GB/Z 195 45 项自查 |
| `tests/test_tools_and_bus.py` | 13 | 工具白名单与审计、仿真超时、事件总线幂等/死信/离线/P95、心跳、应用总线 |
| **合计** | **119** | 全量通过（`reports/integration_test_report.txt`） |

## 三条红线与关键约束的系统落位

| 约束 | 落位 |
|------|------|
| C-4 数据不出域 | 全部模型/工具/知识库为本仓库本地确定性实现，无外部网络调用 |
| 红线一：进化只在离线/影子 | `SA-05` 列入 `OFFLINE_ONLY_AGENTS`；无产线写能力；`parameter_write` 白名单仅 `SA-04`；G6 双签 |
| 红线二：\|b\|≤0.1mm | `bias_exceeded()`；SA-02 结果携带 `bias_mm`；超限即 `guardian.freeze("R-2_bias_exceeded")` 冻结闭环并转只读 |
| 红线三：累计 ±8% 人工复位 | `guardian.note_applied()` 跟踪功率/焊速/气流量累计偏移；≥8% 冻结；`manual_reset(approver)` 必须授权人签认 |
| SA-07 否决不可覆盖 | 编排器/SA-04 只能遵循 `GateDecision.allowed`；冻结状态一律拒绝 |
| 失败即降级 | 任一子体失联/超时/越权 → 系统退回“只检测不优化”，任务标注降级与注解，不停线、不越权写 |
| 结论四要素 | 产出子体、生效契约版本、证据编号、执行时刻缺一不得写入档案（`InvalidConclusionError`） |

## 文档索引

- [docs/00_上传文档解析纪要.md](docs/00_上传文档解析纪要.md) — 7 份上传文档的解析摘要与落点映射
- [docs/01_总体技术架构设计说明书_V3.0.md](docs/01_总体技术架构设计说明书_V3.0.md) — 系统总体技术架构（六层/八体/五记忆/七门控/三红线）
- [docs/02_多子智能体系统落地设计与代码架构.md](docs/02_多子智能体系统落地设计与代码架构.md) — 代码模块、类职责、关键流程与降级路径
- [docs/03_契约与接口规范.md](docs/03_契约与接口规范.md) — 消息信封、10 类契约、工具/事件契约、版本兼容
- [docs/04_集成测试计划与验收报告.md](docs/04_集成测试计划与验收报告.md) — 测试策略、11 个文件 119 用例与验收结论
- [docs/05_数据接入与合规工具说明.md](docs/05_数据接入与合规工具说明.md) — P0 数据接入清单、RFI 裁定、GB/Z 195 自查工具使用说明
