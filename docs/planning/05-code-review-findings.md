# 05 · 代码审查报告：Agent 执行链路的真实缺陷

> 审查对象：`evidenceclass-agent`（当前 HEAD）
> 审查日期：2026-11-11
> 审查方式：全量静态阅读 + 关键结论逐条人工复核（所有条目均附文件行号与代码片段）
> 审查范围：`packages/agent_runtime`、`packages/model_gateway`、`packages/contracts`、`packages/evidence_engine`、`packages/persistence`、`packages/media_pipeline`、`apps/worker`、`apps/api`

---

## 摘要：一句话结论

> **基底模型层与契约层的设计是好的，编排层是演示壳。**

具体说：
- `model_gateway/interfaces.py` 的 7 个 Protocol 干净、`contracts` 的 null-not-zero 方法论清晰、`verifier` 的 16 类检查实打实存在——**这些是真资产**；
- 但 `AgentGraph` 的节点**只写 trace 字符串、不做任何实际工作**，真实执行全部在 `apps/worker/runtime.py:788-1044` 的 `_publish_perception_result` 里完成，绕开了工具注册表、绕开了校验门、绕开了预算层、绕开了规划器。

这就是"用着不顺手"的根源：**你看到的编排是假的，真正干活的地方没有经过任何治理。**

### 一个必须先讲清楚的判断

**这不是"改几个 bug"的量级，是"编排层要重写一层壳"的量级。** 但好消息是：底层能力（模型网关、契约、指标引擎、校验器）都在，不需要推倒重来。工作量集中在 3 个文件的重构。

---

## 一、P0 阻塞级（6 项，必须先修）

### P0-1　编排图是空壳，真实执行绕开了整张图

**证据** `packages/agent_runtime/graph.py:197-241`
```python
elif node == "transcribe_audio":
    state = _update(state, node, trace="audio transcribed")   # 没调 ASR
    next_node = "observe_media"
elif node in {"observe_media", "observe_image"}:
    calls = int(context.get("vlm_calls", 0)) + 1
    context["vlm_calls"] = calls
    state = _update(state, node, tool_calls=state.tool_calls + 1,
                    trace="media observed")                   # 没调 VLM
elif node == "compute_metrics":
    state = _update(state, node, trace="metrics computed")    # 没算指标
elif node == "verify_claims":
    state = _update(state, node, trace="claims verified")     # 没过校验门
```
真实执行在 `apps/worker/runtime.py:389-392`：
```python
if result.final_status == "SUCCEEDED":
    timeline.measure("artifact_ms", self._publish_result, job_id, run_uuid, mode)
```
即：**图先假装跑完，跑完之后再单独去干真活。** 图上的节点顺序与真实时序（抽帧→VLM→OCR→引擎→发布）完全无关。

**影响**：
- 检查点记录的是假进度，`resume` 从假位置恢复；
- 论文里"状态机驱动 / 智能体编排"这一节**无法由代码支撑**，审稿人一查就穿；
- 任何在节点上挂的治理（预算、幂等、重试）全部失效。

**修复方向**：把 `_publish_perception_result` 里的逻辑下沉成图节点的 handler，图节点调用 handler 而不是写 trace。这是后续所有修复的前提。

---

### P0-2　`ToolRegistry` 和 `ConstrainedPlanner` 只在测试里被实例化过

**证据**（全仓库 grep 结果）
```
packages/agent_runtime/graph.py:57            self.planner = planner or ConstrainedPlanner()
packages/agent_runtime/langgraph_runtime.py:63  planner = planner or ConstrainedPlanner()
tests/unit/agent_runtime/test_stage7_runtime.py:164  registry = ToolRegistry()   ← 仅测试
tests/unit/agent_runtime/test_stage7_runtime.py:190  registry = ToolRegistry()   ← 仅测试
```
`apps/` 下**没有任何一处**调用 `ToolRegistry.register()`。

**实际在跑的"工具调用"**（`runtime.py:902-924`）：
```python
for frame_ref, frame_seconds in zip(frame_refs, frame_seconds_list):
    result = vision_model.observe(VisionRequest(...))   # 直接裸调用
```

**影响**：`tools.py` 里那套超时、重试、幂等键、缓存、`ToolContext` 工作区校验——**全部是没跑过的代码**。你现在实际使用的路径没有任何工具层保护。这也是"不顺手"的直接原因：想加一个工具，得去 `runtime.py` 里改流程，而不是注册到注册表。

**修复方向**：把 6 个感知动作（observe/transcribe/ocr/metrics/verify/publish）注册成真实 `ToolSpec`，图节点只做 `registry.invoke(name, args)`。

---

### P0-3　不存在 function calling，工具调用靠 prompt 拼 JSON

**证据** `packages/model_gateway/interfaces.py:23-35` —— 7 个 Protocol 全部是单方法，`ChatRequest` 里**没有 tools/functions 参数**：
```python
@runtime_checkable
class ChatModel(Protocol):
    def chat(self, request: ChatRequest) -> ChatResult: ...
```

**证据** `packages/model_gateway/glm.py:160-169` —— 把 JSON Schema 内联进 prompt，并手写自然语言约束：
```
"绝不要用空对象 {}"
"同一取值在数组里只能出现一次"
```
`local_qwen.py:74-90` 又用**另一套完全不同的提示词**做同一件事。

**影响**：
- 换模型要改 prompt 文本，这是最不顺手的地方之一；
- 论文若声称 "function calling" 与实现不符；
- 两套 prompt 各自维护，已经开始漂移。

**修复方向**：在 `ChatRequest` 上增加 `tools: list[ToolSchema] | None`，由各 adapter 自行映射到原生 function calling / 或降级为结构化输出。**降级必须显式记录，不能静默。**

---

### P0-4　结构化输出重试不把错误回喂模型，且修复轮不退避

**证据** `packages/model_gateway/resilience.py:266, 281-283`
```python
result = operation(repairs > 0)          # 只传了一个 bool
...
if isinstance(exc, SchemaParseError) and repairs < self._policy.max_schema_repairs:
    repairs += 1
    continue                              # 无 sleep，无错误内容传递
```
`local_qwen.py:125-130` 拿到 `ValidationError` 后只换一句固定的加强提示词，**不告诉模型哪里错了**。

**影响**：修复轮大概率重复同一错误；且连续重试不 sleep，会打满模型厂商的速率限制器。

**修复方向**：`operation` 签名改为接收 `(last_error, attempt)`，把 Pydantic 的具体错误字段回喂进 prompt；修复轮加退避。

---

### P0-5　没有配置模型时静默退化成 Fake，产出"看起来正常"的假结果

**证据** `apps/worker/runtime_bootstrap.py:111-121`
```python
if configured.lower() in _PLACEHOLDER_MODEL_PATHS:
    logger.warning("…本次使用离线占位模型")
    return FakeModelGateway()              # ← 只 warning，不报错
```
而 `fake.py:89` 返回固定 fixture，**完全不读 `request.response_schema`**。

**影响**（这是最危险的一条）：
- 任务状态是 `SUCCEEDED`，报告有数字，界面正常；
- 但数字全部来自 fixture，**不是观测结果**；
- 对论文是数据污染级风险：一次误配置可能让你把假数据当实验结果写进论文。

**修复方向**：占位模型必须让结果带上 `is_synthetic=True` 标记并贯穿到报告与界面；或者在需要真实观测的路径上直接拒绝启动。

同类问题：`runtime_bootstrap.py:400-403` OCR 用 `except Exception: return None`。

---

### P0-6　付费模型定价为 `None`，必然抛 `UnknownCostError`，预算层直接崩

**证据** `runtime_bootstrap.py:106`
```python
pricing=free_pricing() if spec.free else None
```
配合 `resilience.py:87-96`
```python
if usage.cost_usd is None:
    raise UnknownCostError
```

**影响**：除 `local-qwen` / `fake` 外，**任何云端模型都跑不通**。这解释了一个很可能的实际体验：想换云端模型，一跑就报错，但错误信息指向"成本未知"，很难联想到是定价没配。

**修复方向**：定价缺失时不应该抛错，而应该记 `cost_known=False` + 继续执行（预算层降级为"只记 token 不记钱"），或者启动时就校验并给出明确指引。

---

## 二、P1 重要（14 项）

### 2.1 核心主张被代码违反（这几条最伤论文）

**P1-1　`metrics.py:75` 把"未观测到教师指导"判成 0 分**
```python
guidance_observed = teacher.get("patrolling") is True or teacher.get("guiding_students") is True
guidance = 100.0 if guidance_observed else (0.0 if mode == "video" else None)
```
`else` 分支把「明确观察到没有」和「字段缺失/模型没输出」当成同一件事。**直接违反本项目自己声明的 `unknownValuePolicy: "null-not-zero"`**（`result_builder.py`）。
影响：证据缺失 → 得最低分 → 下游 `evaluate_rubric` 把这个 0 当真实值加权。这是"凭缺失数据生成结论"，正是本项目要禁止的。
修复：只有键明确为 `False` 才返回 `0.0`，键缺失返回 `None`。

**P1-2　`scoring.py:42-43` 读错键名，"未达标项"校验永远失效**
```python
below_minimum = "min" in rule and value < float(rule["min"])
```
而 `contracts/rubric.py` 的 `RubricTarget` 字段是 `minimum` / `maximum`。两个条件**永远为 False**，`missed_targets` 永远返回空列表。
影响：评语里永远看不到"未达标"，但核查者以为这项检查存在。

**P1-3　`metrics.py:96` 把 0 秒时长当成 1 秒**
```python
float(frame.get("observationDurationSeconds") or 1.0)
```
`or 1.0` 同时命中 `0`、`None`、缺失三种情况。`validation.py` 对 `== 0` 抛错，但聚合函数在这里绕过了那道检查。
影响：同一份证据两次聚合结果可能取决于调用路径，**破坏可复现性**。

**P1-4　`evidence_id` 的 `ordinal` 依赖列表位置**
`packages/evidence_engine/evidence.py:95,106`
```python
source_ref = str(frame.get("frame_id") or f"frame-{frame_index + 1}")
ordinal = frame_index * 1_000_000 + fact_index
```
ID 本身是内容哈希（`sort_keys=True`，这点做对了），但 `ordinal` 和 `source_ref` 取自列表下标。帧顺序一变（分段合并、模型重跑顺序不同），同一事实就得到不同 ID，**`review_items` 和 `artifacts` 里存的旧 ID 全部失联**。
修复：`source_ref` 必须由 `frame_id` 强制提供，缺失抛错；`ordinal` 改为帧内 fact 的哈希排序序号。

### 2.2 编排与工具层

**P1-5　`verify_claims` 节点是空的，生产链路从未经过校验门**
唯一生产调用点在 `apps/api/main.py:403`（一个报告接口），与 worker 的 agent run 无关。
影响：worker 产出的报告从未过 16 项检查，**"publishable" 语义在 agent 链路里不存在**。

**P1-6　`resume()` 恢复后丢失全部产出**
`runtime.py:401-445`：`resume` 分支里**没有 `_publish_result` 调用**（对比 `run` 分支 389-392）。人工复核通过后，任务可能 `SUCCEEDED` 但没有任何 artifacts。

**P1-7　检查点双轨互相打架**
`packages/persistence/agent_runtime.py:97-114` 的 `latest_success()` 只读单指针 `run.checkpoint_id`，**不按节点匹配**；`graph.py:129-151` 恢复后又用写死的 `resume_node="compute_metrics"`（`runtime.py:441`），忽略 checkpoint 里记录的 `step.node`。
另一轨 `langgraph_runtime.py:232` 用 `InMemorySaver` 以 `thread_id` 存，两套键空间相同但互不可见。
影响：多 worker 并发恢复时，A 的 checkpoint 被 B 覆盖。

**P1-8　预算记账函数从未被调用**
`budget.py::before_model_call` / `record_model_output` 在 `graph.py` 里**无调用点**；`graph.py:152` 每次 run 新建 `BudgetTracker(usage=None)`，跨恢复不累计。
另外 `check_available` 用 `>`（62-69）而 `record_*` 用 `>=`（73/81/99/104），边界语义不一致。
影响：成本上限完全失效。

**P1-9　工具超时后线程仍在跑**
`tools.py:143,166`：每 attempt 新建 `ThreadPoolExecutor(max_workers=1)`，超时时 `shutdown(wait=False, cancel_futures=True)`。Python 无法强杀线程，工具可能已产生副作用却被记为失败并重试。`tools.py:163` 的 `except Exception` 把所有异常当可重试。

**P1-10　`_run_optional_stage` 吞掉除 EgressDenied 外的一切异常**
`runtime.py:761-774`：ASR/OCR 的任何编程错误（含 `AttributeError`、`TypeError`）都被降级成"跳过"事件。
影响：真实 bug 被静默，排查时看到的是"增强项已跳过"。

### 2.3 持久化与契约

**P1-11　outbox 停在 `PUBLISHING` 就永久不出**
`packages/persistence/outbox.py:26,37-43`
```python
.where(OutboxEvent.status == "PENDING").limit(...)
event.status = "PUBLISHING"
# 提交事务后才 send()
```
只有 `PENDING` 会被取出。进程在 commit 后、send 前崩溃，这条投递**永久不发出**。
影响："至少一次投递"这个承诺不成立。

**P1-12　三处 `server_default` 把"未设置"固化成具体值**
- `models.py:320-321`：`source_type` 默认 `"observation"`，**不在契约枚举 `["image","video","transcript","ocr","knowledge"]` 里**，且无 `CheckConstraint` 兜底；
- `models.py:341-342`：`schema_version` 默认 `"contracts.v0.1"`，契约升级后旧行不变；
- `models.py:134`：`DeletionAudit.reason` 默认 `"user_request"`，**审计记录凭空多出一个未发生的理由**。

这正是项目自己在 `models.py:94-95` 注释里记录过的事故模式，只是没在全表铺开。

**P1-13　`checkpoint_state_json` 无版本列**
`models.py:223` 只存 `JSON`，`agent_runtime.py:82,105` 直接 `model_validate_json`。`AgentState` 一加必填字段，所有历史 run 在 `latest_success` 处抛 `ValidationError`，续跑彻底失败且无降级路径。
另 `checkpoint.py:30` 用 `sha256(repr(value))` 做哈希——`repr` 跨 Python 版本不稳定，dict 顺序敏感。

**P1-14　`contracts/base.py:13` 契约对象未冻结**
只有 `extra="forbid", strict=True, validate_default=True`，**没有 `frozen=True`**。校验通过后字段仍可被改写，无法断言"发布出去的就是校验过的那份"。

---

## 三、P2 改进（12 项，按性价比排序）

| # | 问题 | 位置 | 建议 |
|---|---|---|---|
| 1 | 退避用无种子 `random.Random()`，不可复现 | `resilience.py:244` | 注入 seed，写入实验配置 |
| 2 | `@runtime_checkable` 只查方法名不查签名，接口漂移不可检测 | `interfaces.py:1-56` | 加契约测试：对每个 adapter 用同一组用例跑一遍 |
| 3 | `OcrItem.confidence` 默认 `0.0`，与 Vision 的 null-not-zero 矛盾 | `contracts.py:236-239` vs `112-121` | 统一为 `None` |
| 4 | `planner.py:133` 把未执行的策略无条件写进 plan | `policy_notes=[...]` 写死 | 按实际执行结果生成 |
| 5 | 区域词表三处不一致，`REGION_KEYS` 缺 `teacher_zone` | `validation.py:8` | 提到契约层做唯一来源 |
| 6 | `actions.py:39` 证据关联只是 `.slice(:3)`，挂错证据 | `evidenceIds[:3]` | 按规则命中的证据筛选 |
| 7 | `probe.py:67` 10 分钟硬上限，长课永远走不到分段 | `max_duration_seconds=600.0` | 超长时先分段再合并 |
| 8 | `merge_segment_results.py` 与 `segments.py` 两套并行实现，前者帧时间舍入到秒 | 删除该脚本 | 统一走 `segments.py` |
| 9 | `verifier.py:149` 传空 `enabled_checks` 会关掉全部检查并返回 `publishable=True` | 无下限保护 | 至少一条检查必须启用 |
| 10 | 超长函数：`graph.run()` 162 行、`verifier.verify()` 281 行、`transition()` 58 行 | — | 拆分 |
| 11 | `langgraph_runtime.py` 整份复刻 `graph.py`，节点名还不一致 | 应合并为一套 | 二选一保留 |
| 12 | 魔法数字散落各处（`tools.py:44` 30s、`budget.py:23-29` 7 个、`queue.py:44` max_workers=2 等） | — | 收进配置 |

---

## 四、做对了的地方（不要改）

这些是项目的真实资产，重构时**必须保住**：

| 项 | 位置 | 说明 |
|---|---|---|
| `stable_evidence_id` 用 canonical JSON + sha256 | `evidence.py:33-48` | **不是随机 UUID**，可复现性主张本身成立 |
| 抽帧用整数 bin-center 公式 | `sampling.py::uniform_timestamps` | `((2i+1)*d)//(2n)`，无浮点累积误差 |
| `safe_percentage` 除零返回 `None` | `metrics.py:40` | 正确 |
| `weighted_score` 遇 `None` 返回 `None` | `scoring.py` | 不伪造分数 |
| `percentage_distribution` 分母 ≤0 全填 `None` | — | 正确 |
| 六标签 `min_length=6` + 集合相等双重校验 | `media_pipeline/vision.py:64-71` | 模型漏输出直接抛错，不降级 |
| `json_renderer` 用 `sort_keys=True` | — | 正确 |
| 三层出境策略 + `models.py:94` 事故留档 | `policies.py` | 说明已意识到 server_default 的危害 |
| `verifier` 16 类检查 + `REQUIRED_CHECK_CODES` | `verifier.py:15-50` | 实打实存在，与申报书八类一一对应 |

---

## 五、修复路线：分三批，不要一次全动

### 第一批（约 3–4 天）· 让系统"不说谎"
先修那些会产出假结果的，不碰架构：

1. P0-5 占位模型打 `is_synthetic` 标记并贯穿到报告/界面
2. P0-6 定价缺失降级为"只记 token"，不抛错
3. P1-1 `metrics.py:75` 改为缺失返回 `None`
4. P1-2 `scoring.py:42` 改读 `minimum`/`maximum`
5. P1-3 `metrics.py:96` 去掉 `or 1.0`
6. P1-14 `contracts/base.py` 加 `frozen=True`

> **这一批做完，你的实验数据才敢用。** 建议先做这批，再碰架构。

### 第二批（约 5–7 天）· 让编排"变真"
这是你说的"不顺手"的根治：

1. **P0-1 + P0-2 一起做**：把 `_publish_perception_result` 下沉为图节点 handler；6 个感知动作注册成 `ToolSpec`；图节点改为 `registry.invoke()`；
2. P1-5 把 `ClaimVerifier` 接进 `verify_claims` 节点（这是项目的核心主张，必须真跑）；
3. P1-8 把 `BudgetTracker` 接进节点；
4. P1-7 checkpoint 按节点匹配，删掉写死的 `resume_node`；
5. P1-6 `resume` 补 `_publish_result`；
6. 删除 `langgraph_runtime.py`，两套合成一套。

### 第三批（约 4–5 天）· 让模型层"好换"
1. **P0-3** `ChatRequest` 加 `tools` 字段，adapter 映射原生 function calling，降级要显式记录；
2. **P0-4** 重试回喂具体校验错误 + 退避；
3. P2-2 加 adapter 契约测试（同一组用例跑所有 adapter）；
4. P2-1 退避注入 seed。

### 暂缓（不影响论文，别现在花时间）
第三列 P2 里的大部分、超长函数拆分、魔法数字收敛。这些等前两批稳了再说。

---

## 六、对论文的直接影响

| 论文主张 | 当前代码能否支撑 | 修完哪批才能支撑 |
|---|---|---|
| 「状态机驱动规划—执行—校验—复核—发布」 | ❌ 节点是空壳 | 第二批 |
| 「16 类确定性检查拦截不可支撑结论」 | ⚠️ 校验器存在，但 worker 链路没调用 | 第二批 |
| 「模型不参与数值计算」 | ⚠️ 大体成立，但 `metrics.py:75` 违反 | 第一批 |
| 「同一输入必得同一输出」 | ❌ 退避无种子、`repr` 哈希、`or 1.0` | 第一 + 第三批 |
| 「工具调用经白名单与工作区校验」 | ❌ 注册表未被使用 | 第二批 |
| 「可复现的验证脚本」 | ❌ 目前跑出来的指标含假数据风险 | 第一批 |

**最需要警惕的一条**：如果现在就按现有代码跑实验并写论文，**P0-5（假模型静默降级）和 P1-1（缺失判零）可能让论文里的核心数字是假的**。这两条必须在跑任何实验之前修掉。

---

## 七、一句话给决策

**建议顺序：第一批（3–4 天，修正确性）→ 先跑一次实验拿到干净基线 → 第二批（5–7 天，修编排）→ 第三批（4–5 天，修模型层）。**

不要先动编排层。因为编排重构期间系统会暂时不可用，而你还没拿到一份可信的基线数据；先修正确性拿到基线，重构时才有对照可以验证"重构没改变结果"。
