# 01 · EvidenceClass Agent 改进规划

> 基线：当前完成到阶段 13（`docs/stage-13-acceptance.md`），`ruff` 干净、315 项单元测试通过。
> 目标：把项目从「可验收」推到「**可发论文 + 可交付**」。
> 编制日期：2026-09-26。

---

## 一、现状盘点

| 层 | 已完成 | 关键缺口 |
|---|---|---|
| 确定性层 | 证据契约、指标计算、哈希、工件一致性 | — |
| AI 能力层 | 六类能力协议（Chat/Vision/ASR/OCR/Embedding/Reranker）、网关、重试与预算 | 真实模型未授权，延迟/token/成本全部记 `null` |
| 媒体层 | FFprobe 校验、全局时间轴抽帧、VAD、OCR、VLM 观测 | **ASR 未接入 worker**（`stage-13` 明确列为 gap） |
| 检索层 | 授权-发布生命周期、pgvector Top-K、注入边界、引用发布门 | — |
| 智能体层 | LangGraph 条件图、工具注册表、检查点恢复、人工复核 | — |
| 控制面 | Job/Agent Run/Tool Call 三套状态机、Outbox、SSE、幂等 | — |
| 安全与合规 | RBAC（4 角色）、egress policy、文件安全、删除审计、威胁模型 | 无 lock file / SBOM / 密钥扫描 |
| 可观测 | 七类关联 ID、JSON 日志、Prometheus 指标、故障注入 10 场景 | — |
| 评测 | 数据卡 v1、标注手册 v1、固定 test split 机制 | 全是合成 fixture，**无真实标注数据** |
| 模型 | Fake + `LocalQwen35Adapter`（0.8B，标注为 temporary） | 小模型幻觉（无学生的图也会答「有学生」） |

---

## 二、改进目标（三级）

- **L1 工程闭环（必须）**：ASR 接入 → 真实模型适配与实测 → 依赖锁定与供应链安全。
- **L2 论文可评测（必须）**：真实标注数据 → 污染集扩容 → 评测台可比化。
- **L3 可交付（应做）**：一键部署 + 合成 Demo 数据 + 使用与隐私文档。

---

## 三、改造清单

### M1 · ASR 接入 worker 【P0】

| 项 | 内容 |
|---|---|
| 现状 | `packages/media_pipeline/audio.py` 已实现且有测试，但 `apps/worker/runtime.py` 只观测帧，视频任务**不产生任何语音证据** |
| 目标 | 有音轨视频 → 出现 `transcribe_audio` 节点 → 语音证据带全局毫秒时间戳 → 参与段合并与指标 |
| 涉及文件 | `apps/worker/runtime.py`、`packages/agent_runtime/state_machines.py`、`packages/agent_runtime/graph.py`、`packages/media_pipeline/audio.py`、`packages/model_gateway/funasr_http.py` |
| 验收 | ① 新增端到端测试：有音轨视频必须经过 ASR 节点且证据含全局时间戳；② 无音轨视频**不得**经过该节点（沿用阶段 7 的边界）；③ 新增 `scripts/accept-stage-14.ps1` 覆盖 |
| 工作量 | 中（约 3–5 天） |
| 我做 | 改图与 worker、补测试、补验收脚本 |
| 你做 | 本地准备一段**有音轨的真实/合成课堂视频**，跑一遍确认 ASR 服务可达（FunASR 或 faster-whisper） |

### M2 · 模型层：从占位到可授权真实模型 【P0】

| 项 | 内容 |
|---|---|
| 现状 | `LocalQwen35Adapter` 自述为 temporary functional substitute；0.8B 会幻觉；`stage-12` 明确真实 VLM/ASR/LLM 的延迟、token、成本**全部未测** |
| 目标 | 接入一个可授权的真实多模态模型，把 `stage-12` 基准里的 `null` 换成实测值；本地小模型降级为「离线可复现档」 |
| 涉及文件 | `packages/model_gateway/`（新增 adapter）、`packages/model_gateway/egress.py`、`apps/worker/runtime.py`、`evals/run_stage12_benchmark.py` |
| 验收 | ① 基准脚本输出非 `null` 的 `vlm_ms / tokens / cost`；② `model_calls` 表记录真实成本；③ egress policy 在 `local_only` 下仍能拦住外部调用（回归保护） |
| 工作量 | 中（约 3–4 天） |
| 我做 | 写 adapter、成本记账、回归测试 |
| 你做 | **定选型并提供授权**（API Key 或本地 7B+ 权重路径）；决定预算上限 |

### M3 · 验证层：Claim Verifier 扩展 【P0】

| 项 | 内容 |
|---|---|
| 现状 | 20 条污染草稿全拦截，但检查项与样本都偏少，无逐类指标 |
| 目标 | 检查清单参数化 → 污染集扩到 **≥100 条**（每类 ≥12 条）→ 输出逐类拦截率与误杀率 |
| 涉及文件 | `packages/agent_runtime/`（verifier）、`evals/run_verifier_eval.py`、`docs/evaluation/` |
| 16 项检查 | ① 数值无溯源 ② 未知证据 ③ 跨任务证据 ④ 未知引用 ⑤ 跨工作空间引用 ⑥ 无支撑结论 ⑦ 未知当 0 ⑧ 因果归因 ⑨ 心理推断 ⑩ 图像范围越界 ⑪ 工件不一致 ⑫ 身份推断 ⑬ 引用未发布 ⑭ 引用版本不一致 ⑮ 未授权引用 ⑯ 无支撑时序结论 |
| 口径说明 | 早期版本只写了 12 项，后补 ⑬–⑯ 四项引用与时序检查。**以代码 `verifier.CHECK_CODES` 的 16 项为准**（2026-11-13 对齐） |
| 验收 | 脚本输出逐类拦截率 + 误杀率 + 逐检查消融（含翻转用例），并写入评测报告 |
| 工作量 | 中（约 4–6 天） |
| 我做 | 写评测脚本、批量生成对抗样本草稿 |
| 你做 | **逐条复核「这条是否真的应当被拦截」**——这是论文的 ground truth，必须由人裁定，不能由模型判定 |

> 状态更新（2026-09-27）：检查清单已参数化（`ClaimVerifier.enabled_checks` / `CHECK_CODES`），
> 消融评测脚本 `evals/run_verifier_eval.py` 已可复算逐类指标与逐检查贡献。
> **但污染集当前为 60 条（41 缺陷 / 19 干净），尚未达到「≥100 条、每类 ≥12 条」的验收线**，
> 且所有用例均为合成草稿，未经人工逐条裁定。这两项仍是未完成的验收条件。

### M4 · 评测层：把 evaluation center 变成可比实验台 【P1】

| 项 | 内容 |
|---|---|
| 目标 | 固化 release config；支持两次运行对比；错误切片按标签/时长/相机导出 |
| 涉及文件 | `packages/persistence/`、`apps/api/main.py`、`evals/` |
| 验收 | 同一数据集两次运行可产出可 diff 的聚合指标；切片可导出 CSV |
| 我做 | 全部代码 |
| 你做 | 定义「什么算一次可发布的评测」并签字确认 |

### M5 · 数据层：标注流程落地 【P0 — 硬 gate】

| 项 | 内容 |
|---|---|
| 现状 | `annotation-manual-v1` 已定义六标签、30 单元重叠集、Cohen's kappa 要求，但**没有可用工具链，也没有数据** |
| 目标 | 采样帧导出 → 双人独立标注 → 分歧裁决 → kappa 报告 → 冻结 test split |
| 涉及文件 | 新增 `tools/annotation/`（导出器、标注 Web 页或 CSV 模板、kappa 计算、split 冻结器） |
| 验收 | 一份 `docs/evaluation/data-card-v2.md` + 可复算的 kappa 报告 + 冻结的 split 清单 |
| 工作量 | 工具约 3–4 天；标注本身是人力成本 |
| 我做 | 写工具链、算 kappa、生成 data card |
| 你做 | **不可替代**：① 拿到课堂录像授权（或选定公开授权视频源）；② 亲自标注；③ 找第二标注人；④ 裁决分歧 |

### M6 · 可复现与供应链 【P1】

| 项 | 内容 |
|---|---|
| 现状 | 无 lock file / SBOM / 密钥扫描（`stage-13` 明确列为 gap） |
| 目标 | 依赖锁定、`pip-audit`、密钥扫描、环境指纹写入 artifact |
| 涉及文件 | `pyproject.toml`、`.github/workflows/`、`scripts/export-env-fingerprint.ps1` |
| 验收 | CI 三个新步骤全绿；artifact 内含环境指纹文件 |
| 我做 | 全部配置 |
| 你做 | 处理网络/权限问题，确认 CI 通过 |

### M7 · 交付层 【P2】

| 项 | 内容 |
|---|---|
| 目标 | 一条命令起全栈；合成 Demo 数据；README；隐私与合规声明模板 |
| 验收 | 干净机器上按 README 可复现启动，跑通一次端到端分析 |
| 我做 | 脚本与文档 |
| 你做 | 在另一台机器上**人工走一遍**验收 |

### M8 · 与教程阶段 14/15 合并

你计划完成到阶段 15、跳过 16–17。**M1 / M6 大概率就是阶段 14/15 的内容**，先按教程验收标准做，再补 M2–M5 的论文专用改造，避免重复劳动。

---

## 四、优先级与排期

| 优先级 | 任务 | 说明 |
|---|---|---|
| P0 | M1、M2、M3、M5 | 缺任一项，论文无法成立 |
| P1 | M4、M6 | 影响论文可信度与可复现性 |
| P2 | M7 | 影响交付与演示 |

建议节奏（每项之间留缓冲）：

```
第 1–2 周   M1 ASR 接入 + M2 模型选型落地
第 3–4 周   M3 校验器扩容 + M4 评测台
第 5–8 周   M5 数据与标注（工具先行，标注并行）
第 9–10 周  M6 供应链 + 全量回归
第 11–12 周 M7 交付 + 冻结实验版本
```

---

## 五、分工总表（一眼看清）

| 序号 | 任务 | 我（AI）能完整做 | 必须有你 |
|---|---|---|---|
| M1 | ASR 接入 | 代码 + 测试 + 验收脚本 | 本地跑真实视频、确认 ASR 服务可用 |
| M2 | 真实模型 | adapter + 记账 + 回归 | 选型、Key/权重、预算拍板 |
| M3 | 校验器扩容 | 评测脚本 + 对抗样本 | **人工裁定 ground truth** |
| M4 | 评测台 | 全部代码 | 定义并确认可发布标准 |
| M5 | 数据标注 | 工具链 + kappa 计算 | **授权、亲自标注、第二标注人、裁决** |
| M6 | 供应链 | 全部配置 | 处理网络/权限、确认 CI |
| M7 | 交付 | 脚本 + 文档 | 异机人工验收 |

> 一句话：**凡是「写代码、写文档、跑脚本」都可以交给我；凡是「涉及真实世界的人、数据、授权、金钱和最终签字」的，只能由你来做。**

---

## 六、验收脚本模板（沿用现有 `accept-stage-*.ps1` 风格）

```powershell
Set-Location -LiteralPath "E:\biomedicine\基于大语言模型的课堂学习行为检测赋能平台-王子豪\evidenceclass-agent"
.\scripts\accept-stage-14.ps1
```

建议新增的验收项：

| 检查 | 期望 |
|---|---|
| ASR 端到端 | 有音轨视频经过 ASR 节点，证据含全局时间戳；无音轨视频不经过 |
| 真实模型基准 | `vlm_ms / tokens / cost` 非 `null` |
| 校验器评测 | 8×2 混淆矩阵输出，拦截率与误杀率均可复算 |
| 供应链 | `pip-audit` 无高危，密钥扫描无命中，lock file 存在 |
| 全量回归 | 现有 315 项测试全绿 |

---

## 七、明确不做的事

- 不追求「识别更多行为类别」——六标签的封闭词表是**设计约束而非缺陷**，扩表会稀释可验证性。
- 不引入「情绪/投入度/注意力」类推断——`annotation-manual-v1` 已明令禁止，且是审稿风险点。
- 不为了数字好看而用合成数据报准确率——违反项目自定的方法论边界（`docs/references/methodology.md`）。
