# EvidenceClass Agent · 当前状态记录

> 记录日期：2026-09-30（下节为 2026-11-14 复核更新）
> 用途：作为后续代码改进、科研立项推进、论文撰写的统一事实基准。只记录实测事实与明确结论，推断处单独标注。
> 配套上位文档：`docs/planning/01-agent-improvement-plan.md`、`02-research-project-application.md`、`03-ei-paper-roadmap.md`。

---

## 0. 复核更新（2026-11-14）

**代码与测试**（实测，非引用）

| 项 | 数值 | 怎么得来的 |
|---|---|---|
| 后端单元测试 | **618 passed** | `pytest tests/unit` |
| 系统核验门 | **10/10** | `scripts/verify-system.py --with-tests` |
| 前端单元测试 | **28 passed**（5 文件） | `vitest run --exclude tests/e2e/**` |
| 前端类型与构建 | `tsc --noEmit` 0 错、`vite build` 通过 | 本地实跑 |
| UI 走查 | 18 个页面状态（12 桌面 + 6 移动）**0 控制台错误 / 0 失败请求 / 0 a11y 硬伤 / 0 溢出** | `runs/ui-review/`，报告 `docs/ui/console-review.md` |

**本轮修掉的两类问题**

1. **UI 层 12 处「写着不成立的事」**：时间显示 2001 年、证据列永远「—」、写死「证据覆盖率
   91%」与「感知 52 条样本」（清单实为 142）、失败任务显示 100%、英文枚举上屏、步骤名
   重复、`/analysis/new` 死路由、`file://` 产物地址、取帧 500、证据页读错任务、设置页
   写死 PostgreSQL、一排「未命名课堂分析」。全部改为「数字来自接口或文件」。
2. **发布链路真 bug**：Windows `MAX_PATH` 260 让 `.meta.json`（263 字符）写失败，
   任务报 `BROKER_UNAVAILABLE`。`FileObjectStore` 改走 `\\?\` 长路径且 root 固定绝对路径；
   `OSError` 从「队列不可达」拆出为 `STORAGE_IO_ERROR`。修完同一任务 FAILED → SUCCEEDED，
   产物可下载、结果页有指标。

**仍未解决的（按优先级）**

| # | 事项 | 性质 |
|---|---|---|
| 1 | **真实课堂标注数据**（RQ1/RQ3/RQ4 全部依赖） | 只能本人完成：授权 → 采集 → 双人标注 → kappa → 冻结 split。`runs/` 下目前没有任何标注产物 |
| 2 | **120 个文件未提交**，最后一次 commit 停在 2026-09-30 | 工程风险：一次误操作就能丢掉两个月的工作 |
| 3 | 文档口径过期：本文件第 4 节写 506 项、`09` 写免费视觉 0/5、`12` 的进度百分比早于 P0-2 完成 | 引用前必须按本节的实测数更新 |
| 4 | 免费视觉模型不可用（实测 0/5、0/3） | 模型能力，不是框架 bug；论文数据不能来自它 |

---

## 0.1 一句话结论（2026-09-30 版，保留备查）

系统可跑通，后端 506 项测试 + 前端 19 项单测全绿；两处已复现的功能缺陷（报告参与度全 0、图片问答被校验门误拦）已在本轮修复；模型层已接入可授权的智谱 GLM 免费档（后续可换）。真正卡住科研与论文的仍是「真实课堂标注数据」这条硬 gate。

---

## 1. 当前可跑通的功能

- 账号与多租户：注册/登录/找回密码、工作空间隔离、四角色（OWNER/ANALYST/REVIEWER/VIEWER）+ 权限点校验。
- 媒体链路：上传 → 探测与完整解码校验 → 按时长自适应抽帧（全局毫秒时间轴）→ 视觉观测 → 证据落库。
- 语音链路：本地 FunASR HTTP 转写，对齐同一时间轴；服务未起时自动跳过，不阻塞画面链路。
- 确定性计算 + 结论校验门：16 项检查，不通过即拦截并留痕。
- 报告问答：基于证据作答，来源标签来自实际使用的模型适配器。
- 云端模型：文本 `glm-4-flash-250414`、视觉 `glm-4v-flash`，工作区级可切换（后续换模型只改 catalog）。
- 出境策略：工作区显式配置 > 部署默认 > 代码兜底 `local_only` 的三层解析。

---

## 2. 本轮修复（2026-09-30）

### 2.1 报告「课堂参与度全为零」

- 现象：图片分析或 30s 视频分析，报告与问答板块的参与度等指标全部为 0。
- 根因：`packages/model_gateway/contracts.py` 的 `VisionObservation` 把五个行为计数（专注/低头读写/举手/讨论/分心）做成必填整数。实测 GLM 数得清总人数（图片 14 人、视频 30 人都对），但分解不清五类行为，只能填 0；确定性引擎又把 0 当成「实测 0%」计算指标，违反项目自身的 `null-not-zero`（未知写 null，不写 0）原则。
- 改法：
  - 五个行为计数改为可空（默认 `None`），边界校验兼容 `None`。
  - `apps/worker/runtime.py` 的 `PERCEPTION_INSTRUCTION` 给出五类行为的明确定义，并明确「数不清写 null，绝不瞎填 0；所填计数之和 ≤ 可见人数」。
  - `packages/model_gateway/local_qwen.py` 的模板与提示词同步。
  - 前端 `ResultsPage.tsx` 的「暂无指标」提示文案更新，去掉过时的 0.8B 说法。
- 效果：数不清时指标显示「暂无数据」而不是假的 0；数得清时给出真数字。
- 关键文件：`packages/model_gateway/contracts.py`、`apps/worker/runtime.py`、`packages/model_gateway/local_qwen.py`、`apps/web/src/features/results/ResultsPage.tsx`。

### 2.2 图片问答被 `NUMBER_NOT_IN_RESULT` 误拦

- 现象：图片模式让它「描述图片」，被结论校验门拦截并报 `NUMBER_NOT_IN_RESULT`。
- 根因：`apps/api/main.py` 的问答路径调用 `verify_answer` 时没有传 `analysis_result`（默认 `None`），`mode` 也写死为 `"video"`，导致答案里任何数字都无法溯源。
- 改法：
  - 新增 `_load_analysis_result`：优先读持久化的 `analysis_result` 产物；对象存储缺失/旧数据时从 `EvidenceItem` 重建一个保守兜底。
  - 问答路径传入真实 `job.mode` 与 `analysis_result`。
- 边界：校验门的 16 项检查与 `NUMBER_NOT_IN_RESULT` 语义**没有弱化**，只是补上生产路径缺掉的确定性结果——描述里的可见人数、板书数字可溯源，凭空编的百分比仍会被拦截。这保住了论文的核心主张「无证据支撑的结论无法发布」。
- 关键文件：`apps/api/main.py`。

### 2.3 基础设施与安全

- 新增 `FileObjectStore`：本地对象存储持久化，重启后报告 / `analysis_result` / 图片不再丢失；`.env.local` 已切到 `EVIDENCECLASS_OBJECT_STORE=file`。
- Token 增加 `iat` / `exp`，过期即拒绝（默认 12 小时，可配）。
- 登录限流：同邮箱连续失败后暂时拒绝登录，防暴力破解。
- 新增配置项并更新 `.env.example`。
- 关键文件：`packages/object_storage/store.py`、`apps/api/auth.py`、`apps/api/config.py`、`apps/api/main.py`。

---

## 3. 关键文件索引

| 想改什么 | 去哪 |
|---|---|
| 感知行为计数契约 | `packages/model_gateway/contracts.py` |
| 视觉观察提示词 | `apps/worker/runtime.py`（`PERCEPTION_INSTRUCTION`） |
| 本地 Qwen 提示模板 | `packages/model_gateway/local_qwen.py` |
| 问答校验门接线 | `apps/api/main.py`（`_answer_for_question` / `_load_analysis_result`） |
| 结论校验门 16 项 | `packages/agent_runtime/verifier.py`（`CHECK_CODES`） |
| 确定性指标计算 | `packages/evidence_engine/metrics.py`、`result_builder.py` |
| 对象存储后端 | `packages/object_storage/store.py`（Memory/MinIO/File） |
| 认证与 token | `apps/api/auth.py` |
| 运行配置 | `apps/api/config.py`、`.env.example` |
| 前端结果页 | `apps/web/src/features/results/ResultsPage.tsx` |
| 评测脚本与资产 | `evals/run_verifier_eval.py`、`evals/datasets/`、`evals/reports/` |

---

## 4. 测试与质量基线（实测）

- 后端全量：`pytest -q` → **506 passed / 5 skipped**（本轮改动前为 504）。
- 前端：`tsc -b --force` 通过；`vitest run --exclude "tests/e2e/**"` → 19 passed。
- 代码检查：`ruff check apps packages tests --select F,E9,I` 通过（改动面）。
- 本轮新增回归测试：null 指标（`tests/unit/engine/test_metrics.py`）、token 过期（`tests/unit/api/test_auth_tokens.py`）、登录限流（`tests/unit/api/test_accounts_and_workspaces.py`）、文件对象存储（`tests/unit/object_storage/test_object_storage.py`）。

---

## 5. 仍需注意的问题（按优先级）

1. `EVIDENCECLASS_AUTH_SECRET` 仍是开发值——对外部署前必须换成随机长串。
2. `EVIDENCECLASS_EXPOSE_RESET_CODE=1`（本地无邮件模式需要）——任何共享部署必须关闭，否则任何人可重置他人密码。
3. `storage/` 下有多个历史 `.db` 文件，当前只用 `evidenceclass-local.db`，其余可清理。
4. 免费档并发低，`glm-4.6v-flash` 易 429（已自动退避），属已知现象。
5. `ruff` 有 3 个既有测试文件的导入顺序告警（未动，避免扩大改动面）。
6. 本轮全部改动**尚未 git commit**（见第 8 节）。

---

## 6. 科研立项与论文状态

### 6.1 四项贡献落点（可直接引用）

| 贡献 | 对应实现 |
|---|---|
| C1 四层职责边界 + 统一证据契约 | `docs/architecture.md`；`packages/evidence_engine/` 确定性指标 |
| C2 模型外的确定性校验门 + 封闭观测词表 | `packages/agent_runtime/verifier.py`；六标签封闭词表 |
| C3 可引用知识检索边界 | 授权-发布生命周期 + 引用版本校验 + 注入隔离 |
| C4 可验证性的量化评测协议 | `evals/run_verifier_eval.py`：逐类拦截率 / 误杀率 / 逐检查消融 |

### 6.2 研究问题状态

| RQ | 状态 |
|---|---|
| RQ1 感知层逐标签质量 | 未开始（需真实标注数据） |
| RQ2 校验门能否拦截不可支撑结论 | **已产出报告** `evals/reports/verifier-eval.v1.{json,md}`（拦截率 100% / 误杀率 0%） |
| RQ3 端到端可验证性 | 未开始（需真实数据 + 冻结 split） |
| RQ4 架构贡献 vs 模型贡献 | 未开始（需 baseline B1–B3 对照） |

### 6.3 必须统一的口径（否则评审会被抓）

- 校验门类目数：代码 `CHECK_CODES` 实为 **16 项**（`REQUIRED_CHECK_CODES` 为 8 项立项核心）；立项书正文写「八类」，`01`/`03` 写「十二类」。**三处必须统一**，建议统一为「八类核心 + 十六项完整」并列表。
- 测试数量：`01` 写 315 项（2026-09-26 基线），实测 **506 项**。引用时必须写明统计日期。
- 污染集规模：`01` 写 60 条，实测 **73 条**，验收线是 ≥100 条且每类 ≥12 条。

### 6.4 硬 gate：真实课堂数据（唯一不可压缩）

- 必须本人做：拿授权 → 采集 → 亲自标注 → 找第二标注人 → 裁决分歧 → 签字冻结 test split。
- 可由 AI 做：抽帧导出、kappa 计算、数据卡、split 冻结工具链。
- 三条路线：A 合作教师授权录制（首选）；B 公开授权课堂视频（须逐条核对平台条款，A6–A9 步骤不减）；C 现有合成 fixture（只能用于契约测试，不能报准确率）。

### 6.5 尚未产出的物

- `docs/paper/related-work-matrix.md`（`docs/paper/` 目录尚未创建）。
- `docs/evaluation/data-card-v2.md` + 可复算的 kappa 报告。
- `tools/annotation/` 标注工具链（目录尚不存在）。
- M2 的 `stage-12` 基准非 `null` 重跑（`evals/run_stage12_benchmark.py`，GLM 已接入但未重跑）。
- 独立「部署指南 + 使用手册」文档（立项核心目标②，目前散在 README 与脚本注释）。

---

## 7. 后续推进建议

### 工程线（继续完善系统）

- 补齐 M2：重跑 `evals/run_stage12_benchmark.py`，把 `vlm_ms / tokens / cost` 从 `null` 换为 GLM 实测值。
- 补齐 M6：依赖锁定、`pip-audit`、密钥扫描、环境指纹。
- 补齐 M5 工具链：`tools/annotation/`（抽帧导出、双人标注页/CSV、kappa、split 冻结器）。
- 污染集扩到 ≥100 条且每类 ≥12，重算逐类指标并写回评测报告。
- 写独立「部署指南 + 使用手册」。

### 论文/数据线（不可压缩，须现在推动）

- 立即联系 1–2 位可提供课堂录像的任课教师（对应 03 文档的 W7–W14 区间）。
- 本周确定正式评测模型（云端或本地 7B+）与预算上限。
- 确认申请书起止年月与预期成果口径，把阶段计划表对齐过去。

---

## 8. 交接提醒

- 本轮改动未提交，建议：`git add -A && git commit -m "fix(agent): null-not-zero perception, qa-gate wiring, persistent object store, auth hardening"`。
- `.env.local`、`..\funasr\`、`storage\*.db` 仍在 git 之外，复制仓库需单独带走。
- 换模型只改 `packages/model_gateway/catalog.py`（唯一事实来源），视觉/文本链路各自独立。