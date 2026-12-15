# 06 · 第一批修复记录（正确性层）

> 日期：2026-11-11
> 对应文档：`05-code-review-findings.md` 的「第一批（约 3–4 天）· 让系统不说谎」
> 状态：**已完成**，全量单元测试 503 项通过，ruff 对改动文件干净

---

## 一、改了什么

| 编号 | 文件 | 问题 | 改法 |
|---|---|---|---|
| **P1-1** | `packages/evidence_engine/metrics.py` | 教师指导分：`else (0.0 if mode=="video" else None)` 把「明确没有」和「字段缺失」合并，缺失时判 0 分 | 新增 `_observed_flag()` 三值读取（True/False/None）；仅当两个标志都确实为 `False` 才给 0 |
| **P1-3** | `packages/evidence_engine/metrics.py` | `float(frame.get(...) or 1.0)` 同时吞掉 0、None、缺失 | 新增 `_duration_weight()`；`None` 兜底为单位权重，`0` 被显式过滤出观察集，负值抛错 |
| **P1-2** | `packages/evidence_engine/scoring.py` | 读 `"min"`/`"max"`，契约字段是 `minimum`/`maximum`，区间判定**永远不触发** | 改读 `minimum`/`maximum`；遇到未知键直接抛错，不再静默返回空列表 |
| **P1-14** | `packages/contracts/base.py` | 契约未冻结，校验通过后字段仍可被改写 | `ConfigDict` 加 `frozen=True` |
| **P0-6** | `packages/model_gateway/resilience.py` | `pricing=None` → `cost=None` → `settle_call` 必抛 `UnknownCostError`，云端模型全部跑不通 | `BudgetLimits.max_cost_usd` 负值表示「金额上限关闭」；该模式下只卡调用数/token/墙钟，`cost_usd` 保持 `None` |
| **P0-5** | `apps/worker/runtime_bootstrap.py` | 本地模型未配置时**静默** `return FakeModelGateway()`，与文件头「选不到模型时失败要吵」自相矛盾 | 改为抛出 `CapabilityUnavailableError` 并给出可操作指引；显式选择 `OFFLINE_PROVIDER` 时保留但打 warning |

---

## 二、两个需要记住的判断

### 2.1 P0-5 为什么改成抛错，而不是「加标记后继续」

原设计文档（`runtime_bootstrap.py:13-15`）自己写着：

> 选了云端模型但没配 API Key 时直接抛 `CapabilityUnavailableError`，
> 而不是悄悄退回占位模型：占位模型会产出看起来正常的观察结果，
> 那等于把「没配好」伪装成「分析完成」。

代码在第 118 行违背了这段设计。所以这不是「补一个新特性」，而是**让实现回到它自己声明过的设计**。

需要离线占位的场景（CI、演示）应显式选择 `OFFLINE_PROVIDER`——那是主动选择，与被动的错误兜底不能合并。

### 2.2 P0-6 为什么不是「给个假价格」

看起来更省事的做法是 `pricing=zero_pricing()`，让成本记成 0。这恰恰是 `runtime_bootstrap.py:104-105` 注释里明确拒绝的事：

> 免费档的费用是**已知的 0**，付费档我们不掌握实时价格 → None（未知）。
> 把未知写成 0 会让成本报表看起来「免费」。

所以正确解法是「允许不知道」，而不是「假装是 0」。现在：
- 金额上限关闭 → `cost_usd=None`，报表显示"未知"，token 与调用数照常受限；
- 金额上限启用 → 未知成本仍然拒绝（保证硬预算的语义不被削弱）。

---

## 三、验证结果

| 项 | 结果 |
|---|---|
| `pytest tests/unit` | **503 passed** |
| `ruff check`（改动文件） | **All checks passed** |
| 契约冻结 | `RubricTarget.minimum = 9.0` → `ValidationError` ✅ |
| 预算关闭模式 | 未知成本可跑通，`snapshot.cost_usd = None`，tokens 正常累加 ✅ |
| 预算启用模式 | 未知成本 → `UnknownCostError` ✅ |

### 新增的 5 条防回归用例

| 用例 | 锁定的行为 |
|---|---|
| `test_missing_teacher_guidance_is_null_not_zero` | 教师行为字段整块缺失 → `None` |
| `test_explicitly_absent_teacher_guidance_scores_zero_in_video_mode` | 明确 `False` → video 下 0.0 |
| `test_teacher_guidance_null_flag_is_treated_as_unobserved` | 字段存在但为 `null` → `None` |
| `test_zero_observation_duration_does_not_gain_weight` | 0 秒帧权重为 0，不再被 `or 1.0` 抬高 |
| `test_aggregate_without_duration_falls_back_to_unit_weight` | 缺时长按单位权重计入 |

---

## 四、一个必须记住的教训：测试和实现错在同一处

`tests/unit/engine/test_metrics.py:70` 原本写的是：

```python
"targets": {"interaction": {"min": 20}, "podiumShare": {"max": 60}},
```

并断言 `missedTargets == ["interaction", "podiumShare"]`。

- **测试输入**用的是 `min`/`max`；
- **旧实现**读的也是 `min`/`max` → 所以测试通过；
- **生产链路**走 `contracts/rubric.py` 的 `RubricTarget`，字段是 `minimum`/`maximum` → 所以**生产环境永远不触发**。

一个 bug 因为测试用例和实现错得一模一样，长期显示为绿色。修完实现后这条测试立刻红，正是它暴露了这个事实。

**通用结论**：当被测对象的输入是手写 dict 而非契约模型时，必须补一条「用契约模型构造输入」的测试，否则键名/字段漂移无法被发现。这条应写进后续测试规范。

同类隐患已记录在 `05-code-review-findings.md` P1-12（`server_default` 给 `source_type` 塞了枚举外的值 `"observation"`）——同一个模式，尚未修复。

---

## 五、下一步（第二批，5–7 天）

按 `05` 号文档的顺序：

1. **P0-1 + P0-2**：把 `_publish_perception_result` 下沉为图节点 handler；6 个感知动作注册成 `ToolSpec`
2. **P1-5**：`ClaimVerifier` 接进 `verify_claims` 节点
3. **P1-8**：`BudgetTracker` 接进节点（现在 `CallEstimate` 只在测试里构造，生产完全没走预算）
4. **P1-7**：checkpoint 按节点匹配，去掉写死的 `resume_node="compute_metrics"`
5. **P1-6**：`resume` 补 `_publish_result`
6. 删除 `langgraph_runtime.py`，两套编排合成一套

**建议在第二批之前先跑一次完整任务，产出 `baseline-v1.json`**——现在正确性已修，这一版基线才有资格作为重构前后的对照。
