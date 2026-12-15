# 15 · P0-2 分阶段修复计划（生产链路真跑编排图）

> 问题：`runtime.py` 先 `graph.run()`（context 里没有 payload / frames / 草稿），
> 再 `_publish_result()` 干全部真活。于是**图在生产环境是空转的**：节点全部走
> 「没有输入」分支，探针翻转只在测试路径成立。
>
> 目标（验收标准）：**把图上任何一个已接线的节点删掉，任务必须失败。**

---

## 为什么不能一次性改完

生产链路里有两类东西被混在一个 300 行的函数里：

| 类别 | 内容 | 应该在哪 |
|---|---|---|
| IO / 凭据 | 读对象存储、调视觉模型、写产物 | worker（图拿不到凭据，刻意边界） |
| 确定性计算 | 引擎算指标、校验门判定 | **图里的节点** |

一次性把两者重排，等于同时改「谁观察」「谁计算」「谁发布」三件事。任何一处错，
现象都是「任务跑完了但结果不对」——最难定位的一类失败。所以分四步，每步都能单独验证。

---

## 阶段 1（已完成）· 拆分观察与发布

**改了什么**

`_publish_perception_result` 拆成两个方法：

| 方法 | 职责 | 是否写产物 |
|---|---|---|
| `_collect_perception(job_id, run_id, mode) -> _PerceptionBundle \| None` | 读存储、语音、抽帧、OCR、逐帧视觉观察、落观察行、构造引擎负载 | ❌ 不写 |
| `_publish_perception_result(...)` | 跑引擎、过校验门、写五件产物、写证据行 | ✅ |

`_PerceptionBundle` 是 frozen dataclass，只带 `workspace_id / payload / report_text /
observed_count / model_name / started_at`——**刻意不含 `engine_result`**，因为引擎属于
图里的 `compute_metrics`，提前算一遍等于绕过图。

**行为变化**：无。

**验证**

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **578 passed**（拆分前基线） |
| 新增 `tests/unit/worker/test_perception_split.py` | 4 条：无存储→`None`、无观察→不写产物、包内无 `engine_result`、包不可变 |
| `ruff`（`runtime.py`） | All checks passed（顺带修掉既有的 `zip()` 缺 `strict=`） |
| 基线 `runs/baseline/after-split/` 对比 `after-batch2/` | engine / graph / verifier **三层哈希全部 SAME** |

基线不变是这一步唯一的验收依据——重构若改变了输出，就说明它不是重构。

---

## 阶段 2（已完成）· 观察前移，图拿到真实上下文

**改了什么**

`run()` 的顺序从

```
graph.run(空 context) → 发布时观察
```

改为

```
观察（_collect_perception） → graph.run(带 payload / 草稿 / asset_refs) → 发布(复用 bundle)
```

`context` 新增：`structured_payload`、`draft_report`、`asset_refs`、`workspace_id`。
发布阶段接收同一个 `bundle`，**不再重复观察**——否则同一素材要付两次模型费用。

顺带做了三件与此配套的事：

| 改动 | 作用 |
|---|---|
| `AgentGraph.run(on_node=...)` 钩子 | 每个节点开始执行时回调一次，用于发进度事件 |
| 节点 → 角色/文案/进度 映射（`_NODE_ROLE` / `_NODE_LABEL` / `_NODE_PROGRESS`） | 界面能显示「三个智能体各自在做什么」 |
| `_graph_context_for(bundle)` | 空白草稿转 `None`，避免拿空文本过校验门 |

**验证**

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **588 passed** |
| 新增 `test_graph_wiring.py` | 3 条：上下文带 payload、空白草稿→None、**给 payload 后证据非空且 gate 非 None** |
| 基线 `after-stage2/` | engine / graph / verifier **三层仍 SAME**（不传 `on_node` 时行为不变） |
| `ruff` | 改动文件 All checks passed |

---

## 阶段 3（已完成）· 发布改用图的结果

**改了什么**

`_publish_perception_result` 不再自己算指标、自己判门：

| 之前 | 现在 |
|---|---|
| `EvidenceEngineService().analyze_payload(bundle.payload)` | `_analysis_result_for(bundle, context["analysis_result"])` |
| `guard_report(...)` | `_verdict_from_gate(state.gate)`（无图结果时才回退到 `guard_report`） |

新增两个纯函数，便于单测：

- `_analysis_result_for(bundle, provided)`：有图结果就直接用，没有才现算；
- `_verdict_from_gate(gate)`：`gate is None` → `checked=False`（**没校验 ≠ 通过**）。

**为什么这一步重要**

指标与校验门现在**只有一处**在执行。之前两处各算一次，虽然结果一致，但
「报告里的数字到底是谁算的」说不清——而这一层要支撑的正是「每条结论都能追溯到证据」。

**验证**

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **592 passed** |
| 新增 4 条测试 | 有图结果不重算、缺结果回退、`gate=None` 不算通过、被拦时保留 issue_codes |
| 基线 `after-stage3/` | 三层仍 SAME |
| `ruff` | 改动文件 All checks passed |

---

## 阶段 4（已完成）· 删除空壳与双轨

**改了什么**

| 项 | 之前 | 现在 |
|---|---|---|
| structured 路径 | `_publish_structured_result` 另写一份「跑引擎 + 写产物 + 写证据行」 | 与感知共用 `_publish_perception_result`，差别只在输入来源（`_bundle_for`） |
| 编排实现 | `AgentGraph` + `langgraph_runtime.py` 两套 | 只留 `AgentGraph`；LangGraph 试做版已删，其 3 条路由测试迁到 `AgentGraph` 上 |
| 续跑 | `resume()` 调 `_publish_result` 不带 bundle → **重新观察一遍** | 首次运行时把输入快照写进 `agent_runs.input_snapshot_json`，续跑读它，**不再调模型** |
| 无输入 | 图照样跑完并发一份没有指标的报告 | `compute_metrics` 无 payload 直接判 `FAILED`，并在 trace 写明原因 |

**一个自己踩的坑**：把 `next_node = "fail_job"` 塞进 `else` 分支时，顺手删掉了
`if` 分支后面那句 `next_node = "narrate_report"`，于是有输入时 `next_node` 停留在
`compute_metrics`，图上出现**无限循环**（靠 `max_steps` 才停下来）。
现象是「一跑就 BUDGET_EXCEEDED」，看着像预算配小了，实际是缺了一行赋值。

**验证**

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **600 passed** |
| `scripts/verify-system.py` | 8 项中 **7 项通过**（当时只剩污染集规模） |
| 新增测试 | `test_missing_payload_fails_instead_of_publishing` + 3 条 LangGraph 迁移用例 |
| 迁移 | `a16b1c2d3e4f_add_agent_run_input_snapshot.py` |

**老库升级注意**：`storage/evidenceclass-local.db` 是由 `create_all` 建表的，
Alembic 管不到它，新增列不会自动出现。启动前补一句：

```sql
ALTER TABLE agent_runs ADD COLUMN input_snapshot_json JSON;
```

或者直接删掉这个本地库重建（会丢本机历史任务，不影响代码）。

---

## 阶段 5（已完成）· 让基线重新说真话，补上发布出口

**起因**：阶段 4 之后重跑基线，`image / video_* / numeric_inconsistent` 四个场景
从 `SUCCEEDED` 变成 `FAILED`，工具调用从 37 掉到 29。一查才发现——**基线一直在被测系统的错误路径上跑**：
它让这些场景空手进图（没有 payload），而生产里 worker 一定会先观察、再由
`_graph_context_for` 把 `structured_payload` 交给图。过去它们「成功」，靠的正是
阶段 3 删掉的那条「无输入也发布」的兜底。

**改了什么**

| 项 | 之前 | 现在 |
|---|---|---|
| 基线场景 | 8 个场景，6 个不带 payload | 每个场景都带 payload，另加一个**故意不带**的 `no_input` 场景锁住新契约 |
| 零证据场景 | 6 个（含 4 个 `SUCCEEDED`） | 3 个，全部是 `FAILED` / `NEEDS_REVIEW` |
| 发布出口 | `publish_report` 不问证据直接标 `SUCCEEDED` | `evidence_ids` 为空即改判 `FAILED`；门未过则 `NEEDS_REVIEW` |

**新挖出的一个洞**：转写路径不经过 `compute_metrics`，所以「无输入即失败」管不到它。
不给转写分段时，图会 `plan_transcript → ingest_transcript → narrate → verify → publish`
一路走完，把一份**既没有证据也没有正文**的报告标成 `SUCCEEDED`。这就是同一个病的另一个出口，
现在由 `publish_report` 的检查堵住，并加了核验项 `publish_requires_evidence`。

**验证**

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **601 passed** |
| `scripts/verify-system.py --with-tests` | 10 项**全部通过** |
| 基线 `runs/baseline/after-stage5/` | 3 轮逐字节一致；证据 42 条、工具调用 40 次、零证据场景 3 个（均非成功态） |
| 新增测试 | `test_publish_refuses_when_no_evidence_was_produced`；`test_resume_node_from_context_is_still_honoured_when_explicit` 改为断言「跳转生效但拒绝发布」 |

**教训**：基线不是「跑通就行」。它一旦偏离生产输入，探针就会安静地失去意义——
这次是靠「阶段 4 之后工具调用莫名少了 8 次」才发现的。

---

## 当前进度

| 阶段 | 状态 |
|---|---|
| 1 拆分观察与发布 | **已完成** |
| 2 观察前移 + 图拿真实 context | **已完成** |
| 3 发布改用图结果 | **已完成** |
| 4 删空壳与双轨 | **已完成** |
| 5 基线对齐生产 + 发布出口 | **已完成** |

五个阶段合起来的效果：**生产链路只有一条计算路径、一套编排，续跑不重跑模型，
没有输入时任务失败，没有证据时不发布。** 每一项都由 `scripts/verify-system.py` 核验。
