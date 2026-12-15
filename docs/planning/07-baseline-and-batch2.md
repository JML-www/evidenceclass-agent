# 07 · 基线 + 第二批（编排变真）进度

> 日期：2026-11-12
> 前置：`06-fix-log-batch1.md`（正确性层已完成）
> 本文件对应 `05-code-review-findings.md` 的第二批

---

## 一、基线已建立（重构前参照）

**脚本**：`scripts/run-baseline.py`
**产物**：`runs/baseline/baseline-v1.json` + `baseline-v1.md`
**结论**：连续 3 轮逐字节一致（`layers_sha256 = 7a031787…`）

基线覆盖三层，全部无模型、无服务、无数据库：

| 层 | 对象 | 确定性 |
|---|---|---|
| engine | `EvidenceEngineService.analyze_payload` × 2 fixture | `taskId` 是内容哈希，`payload_sha256` 稳定 |
| graph | `AgentGraph.run` × 6 场景 | `checkpoint_id` 为 `run_id:序号`，无随机 |
| verifier | `evals/run_verifier_eval.py`（73 条污染集） | 报告 JSON 两次运行哈希一致 |

### 空壳探针（基线记录的关键数字）

| 探针 | 基线值 | 第二批目标 |
|---|---|---|
| 写入 `state.evidence_ids` 的条数 | **0** | > 0 |
| 零证据场景数 | **6 / 6** | 0 |
| `ClaimVerifier.verify` 调用次数 | **0** | > 0 |
| `ToolRegistry.invoke` 调用次数 | **0** | > 0 |

> 这四项全 0，就是「图上节点只写 trace、不干活」的量化证据。

### 一个必须正视的观察

污染集 **73 条，拦截率 100%，误杀率 0%**。这证明「校验规则接对了」，但**不能证明「校验门足够强」**——没有一条用例暴露漏洞。论文若要主张后者，必须补对抗样本（W12 工作）。

---

## 二、第二批第一刀：把校验门接进图（P1-5 已完成）

### 问题

`verify_claims` 节点原来只写一行 `trace="claims verified"`，`ClaimVerifier` 的唯一生产调用点在 `apps/api/main.py:403`（一个问答接口），**worker 产出的报告从未过 16 项检查**。

### 改动

| 文件 | 内容 |
|---|---|
| `packages/agent_runtime/publication_gate.py`（新增） | `verify_draft_report()` / `summarize()`：把校验门封装成可直接调用的步骤，与 API 共用同一套规则 |
| `packages/agent_runtime/state.py` | 新增 `GateSummary` 模型；`AgentState.gate: GateSummary \| None = None` |
| `packages/agent_runtime/graph.py` | 新增 `_verify_claims()`；`verify_claims` 节点改为调用它 |

### 关键设计：三种结果必须可区分

| 情形 | `state.gate` | trace |
|---|---|---|
| 有草稿，通过 | `GateSummary(publishable=True, checked_claims=N)` | `claims verified: N claims, gate passed` |
| 有草稿，被拦 | `GateSummary(publishable=False, issue_codes=[...])` | `claims rejected: K issues across N claims (...)` |
| 没有草稿 | **`None`** | `claims not verified: no draft report supplied` |

**为什么不给第三种返回一个「通过」的空结果**：那样「没校验」和「校验通过」在检查点里完全一样。`None` 是唯一诚实的表示。

### 新增测试（4 条，`tests/unit/agent_runtime/test_publication_gate_wiring.py`）

| 用例 | 锁定行为 |
|---|---|
| 编造数字的草稿被拦 | `87%` 不在 `analysis_result` 中 → `NUMBER_NOT_IN_RESULT`，不进 `publish_report`，转人工复核 |
| 干净草稿通过 | 数字来自 `analysis_result` → `publishable=True`，`checked_claims≥1` |
| 无草稿 | `gate is None`，trace 含 "not verified" |
| 跨任务证据 | `evidence_jobs` 指向别的 job → `CROSS_JOB_EVIDENCE` |

---

## 三、目录整理

**脚本**：`scripts/tidy-repo.py`（默认 dry-run，`--apply` 才动）
**说明**：`docs/repo-layout.md`

结果：`runs/` 从 21 个条目降到 4 个，搬移 56 项 24.5 MB。

### 两条踩过的坑（规则已写进 tidy-repo.py 注释）

1. **`storage/evidenceclass.db` 被 `alembic.ini` 的 `sqlalchemy.url` 引用**，`storage/evidenceclass-api.db` 是 `apps/api/config.py` 的默认 `DATABASE_URL`。搬走会看起来像数据丢失。
2. **`runs/stage-5/` 被 `evals/run_stage11_annotation.py` 当作默认输入**，不是纯输出，不能归档。

**由此确立规则：搬之前先在代码里 grep。grep 得到的一律不动。**

---

## 四、验证

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **507 passed**（原 503 + 新增 4） |
| `alembic current` | 正常返回 `b8f4c2d1e610` |
| `ruff check`（本轮改动文件） | All checks passed |
| `ruff check`（全仓） | 仍有既有问题（`apps/worker/runtime.py:902` B905、`glm.py:250` E501 等），**非本轮引入** |

---

## 五、第二批第二刀：节点改走工具注册表（P0-1 / P0-2 部分完成）

### 新增模块

`packages/agent_runtime/perception_tools.py` 把图上原本会执行的动作注册成 `ToolSpec`：

| 工具 | 输入 | 做了什么 |
|---|---|---|
| `inspect_assets` | 资源引用列表 | 三值判定：`None`=调用方未声明 / `True`=有引用 / `False`=显式空列表 |
| `observe_frames` | 帧 `(asset_ref, timestamp_ms)` | 交给 `ObservationBackend`；未绑定后端时返回 `observed=False` + 限制说明 |
| `transcribe_audio` | 音轨引用 | 同上 |
| `compute_metrics` | 结构化观测 payload | **真实调用 `EvidenceEngineService`**，产出证据 ID 与结果哈希 |
| `verify_claims` | 草稿 + 证据 ID | 走 `publication_gate`，返回三态结论 |

`publish_report` **故意不做成工具**：写五件产物需要对象存储与 job 行，两者都归 worker 所有；做成工具等于把存储凭据塞进图里。

### 注册表带来的治理（原本全是死代码）

`ToolRegistry` 的校验现在真的生效：工作区越界拒绝、输入 schema 校验、超时、有界重试、幂等缓存。
`AgentGraph(tools=...)` 默认构造一个绑定了 `NullObservationBackend` 的注册表——**图永远走注册表，只是没有后端时结果为显式空**，而不是伪造数据。

### 节点改动

| 节点 | 之前 | 现在 |
|---|---|---|
| `inspect_assets` | 只看 `context["asset_valid"]` | 调 `inspect_assets` 工具，三值语义 |
| `transcribe_audio` | 写 `trace="audio transcribed"` | 调工具；未绑定后端时 trace 写 `audio not transcribed` |
| `observe_media`/`observe_image` | 计数器 +1 | 调工具；trace 区分 `media observed` / `media not observed` |
| `compute_metrics` | 写 `trace="metrics computed"` | 调工具跑引擎，**证据 ID 写入 `state.evidence_ids`** |
| `verify_claims` | 写 `trace="claims verified"` | 调 `verify_claims` 工具，结论写入 `state.gate` |

### 仍然空壳的三个节点（如实记录）

| 节点 | 现状 | 待办 |
|---|---|---|
| `ingest_transcript` | 只写 trace | 需要接转写结果的入库 |
| `narrate_report` | 只写 trace，**不产生草稿** | 需要 LLM 表述器（第三批 P0-3 之后） |
| `publish_report` | 只置状态 | 产物写入仍在 `runtime.py`，未下沉 |

> 也就是说：「删掉一个节点任务会失败」这条验收标准**只对已接线的节点成立**。未接线的三个节点删掉后流程照样跑完——这一点必须写进论文的诚实边界，不能声称「五个环节全部落地」。

---

## 六、验收：探针翻转

`scripts/run-baseline.py` 新增两个带真实输入的场景（`video_payload_clean_draft` / `video_payload_polluted_draft`），否则图没有输入、探针会因「没东西可做」而永远为 0，掩盖真正的回归。

| 探针 | 改前 | 改后 |
|---|---|---|
| 写入 `state.evidence_ids` 的条数 | **0** | **14** |
| 零证据场景数 | 6 / 6 | 6 / 8（6 个无输入场景，符合预期） |
| `ClaimVerifier.verify` 调用次数 | **0** | **4** |
| `ToolRegistry.invoke` 调用次数 | **0** | **31** |

### 校验门实际拦截效果

| 场景 | final_status | 证据 | 校验门 |
|---|---|---|---|
| `video_payload_clean_draft` | SUCCEEDED | 7 | **PASS** |
| `video_payload_polluted_draft` | **NEEDS_REVIEW** | 7 | **BLOCK[NUMBER_NOT_IN_RESULT]** |
| 其余 6 个（无 payload） | 见基线 | 0 | `gate=None`（未校验，如实记录） |

**这是「无证据支撑的结论无法发布」第一次在编排链路里成立**：编造 96.4% 举手率的草稿没有走到 `publish_report`，而是转人工复核。

### 一个选值教训

最初用「举手率 87%」做污染草稿，结果**通过了**——因为 fixture 里 `focus=87.5`，落在 `NUMBER_NOT_IN_RESULT` 的舍入容差内。这不是 bug，是测试值选得不巧。换成 96.4% 才真正触发。**写对抗用例时要确认目标值确实不在结果集中，而不是「看起来不像」。**

---

## 七、验证

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **507 passed** |
| 基线可复现性 | 3 轮一致 |
| `ruff check`（本轮改动文件） | All checks passed |
| 引擎层哈希 | `c3895e9f…` / `565ae4e5…` **未变**（正确性修复未被回归） |
| 校验门拦截率 | 1.0 → 1.0（未削弱） |

---

## 八、第二批第三刀：续跑语义 + 预算 + 补完剩余节点

### P1-7 续跑目标改由 checkpoint 携带

**问题**：`runtime.py:441` 把 `resume_node` 写死成 `"compute_metrics"`，忽略 checkpoint 里记录的位置。人工复核通过的续跑点因此与检查点无关。

**改法**：`AgentState` 新增 `resume_node` 字段，`create_review_items` 节点写入 `"compute_metrics"`（因为它只会从 `validate_observations` 进来），`resume` 读取顺序为 `context 显式覆盖 > state.resume_node > state.current_node`。续跑后该字段被清空，避免二次续跑重放同一目标。

### P1-6 续跑补产物发布

`resume()` 分支原来直接 `_finish`，**复核通过后任务 SUCCEEDED 但没有任何 artifacts**。现补上与 `run()` 一致的 `_publish_result`。

### P1-8 预算真正共享

- `graph.run()` 把内部 `BudgetTracker` 放进 `context["budget_tracker"]`，`_invoke` 再交给注册表 → 节点步进与工具调用共用同一份额度（此前工具调用完全不计数）。
- 修掉 `check_available` 的 off-by-one：`>` 改为 `>=`。`before_step` 一直按「达到即耗尽」处理，预检查却允许再多调一次——这是唯一不能有 off-by-one 的地方。

### 补完剩余节点

| 节点 | 之前 | 现在 |
|---|---|---|
| `ingest_transcript` | 只写 trace | 调 `ingest_transcript` 工具，产出内容哈希证据 ID（`T-{sha256[:16]}`，可复现） |
| `narrate_report` | 只写 trace，**不产生草稿** | 已有草稿则沿用；否则调 `narrate_report` 工具。`ReportNarrator` 未绑定时不产生草稿 |

新增 `ReportNarrator` 协议 + `NullNarrator`（不产生任何文本）。**为什么不给一个占位句子**：占位句会被当作真实结论发布，而校验门会拿它去核对它并不描述的证据。

### 此时只剩一个节点归 worker

`publish_report` 仍不做成工具：写五件产物需要对象存储与 job 行。这是**刻意的边界**，不是遗漏。

---

## 九、本刀验收

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **517 passed**（507 + 新增 10） |
| 基线 3 轮一致性 | 一致 |
| 工具调用探针 | 31 → **37**（`narrate_report` / `ingest_transcript` 已计入） |
| 证据探针 | 14（未变） |
| 校验门调用 | 4（未变） |
| `ruff check`（改动范围） | All checks passed |

新增 10 条测试：`test_resume_and_budget.py`（8 条：复核目标记录/批准后续跑并清空标记/显式覆盖仍生效/预算共享/超步数中止/三条边界拒绝）+ `test_publication_gate_wiring.py` 补 2 条（绑定表述器后草稿仍受校验门约束、未绑定表述器时 gate 为 `None`）。

---

## 十、第二批剩余

| 编号 | 内容 | 状态 |
|---|---|---|
| P0-1 | 节点接真实执行 | **7 / 8 已完成**；`publish_report` 刻意归 worker |
| P0-2 | 动作注册成 `ToolSpec` | **已完成**（7 个） |
| P1-5 | 校验门接入 | **已完成** |
| P1-6 / P1-7 / P1-8 | 续跑与预算 | **已完成** |
| — | 删除 `langgraph_runtime.py`，两套编排合一 | 未做 |
| — | worker 侧传入真实预算额度与 `structured_payload` | 未做（要等模型绑定） |

### 下一步

1. **删 `langgraph_runtime.py`**：它的测试（`test_langgraph_runs_three_conditioned_trajectories` 等 4 条）需同步迁移到 `AgentGraph` 或删除。
2. **worker 侧接线**：把真实 `structured_payload` 与 `BudgetLimits` 传进 context。这一步依赖模型绑定，可先留桩。
3. 然后进第三批（模型层 function calling）。

### 必须写进论文诚实边界的一句话

观测 → 证据 → 指标 → 校验 → 表述这五段已由编排图真实执行；**发布段仍由 worker 承担**。因此不能声称「图上完成了发布的全部环节」。
